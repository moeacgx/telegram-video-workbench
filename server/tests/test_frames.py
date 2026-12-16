import shutil
import subprocess
import threading
import time
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image

from app.frames import extract_frame
from app.media_preview import compatibility
from tests.test_assets_api import WINTER, World, msg


FFMPEG = shutil.which('ffmpeg')
pytestmark = pytest.mark.skipif(not FFMPEG, reason='ffmpeg is not installed')


@pytest.fixture
def tiny_video(tmp_path):
    source = tmp_path / 'tiny.mp4'
    subprocess.run([
        FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=32x32:r=10:d=1',
        '-f', 'lavfi', '-i', 'color=c=blue:s=32x32:r=10:d=1', '-filter_complex',
        '[0:v][1:v]concat=n=2:v=1:a=0[v]', '-map', '[v]', '-c:v', 'libx264', '-pix_fmt',
        'yuv420p', '-y', str(source),
    ], check=True, capture_output=True)
    return source


def test_extracts_at_original_timeline_timestamp(tmp_path, tiny_video):
    image = extract_frame(tiny_video, 1500, tmp_path / 'frames' / 'at-1500.jpg')
    pixel = Image.open(image).convert('RGB').getpixel((16, 16))
    assert pixel[2] > pixel[0] * 1.5


def test_frame_api_extracts_from_authorized_cached_original(tmp_path, monkeypatch, tiny_video):
    world = World(tmp_path, monkeypatch)
    world.collect('g-winter', msg(WINTER, 1))
    world.login()
    asset = world.assets()[0]['id']
    url = f'/api/assets/{asset}/frame'
    shutil.copyfile(tiny_video, world.cache / f'{asset}.mp4')
    response = world.client.post(url, params={'ms': 1500})
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'image/jpeg'
    with Image.open(BytesIO(response.content)) as still:
        r, _, b = still.convert('RGB').getpixel((16, 16))
        assert b > 1.5 * r
    assert world.client.post(url, params={'ms': 5000}).status_code == 422
    world.client.cookies.clear()
    assert world.client.post(url, params={'ms': 1500}).status_code == 401


def test_rejects_negative_timestamp(tmp_path):
    with pytest.raises(ValueError):
        extract_frame(tmp_path / 'missing.mp4', -1, tmp_path / 'frame.jpg')


def test_compatibility_preview_is_authorized_and_keeps_original_timeline(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.collect('g-winter', msg(WINTER, 1))
    world.login()
    asset = world.assets()[0]['id']
    path = f'/api/assets/{asset}/preview/compatibility'
    original = world.cache / f'{asset}.mkv'
    assert world.client.get(path).json()['state'] == 'original-missing'
    assert world.client.post(path).json()['state'] == 'original-missing'

    subprocess.run([
        FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=36x36:r=10:d=1',
        '-f', 'lavfi', '-i', 'color=c=blue:s=36x36:r=10:d=1', '-filter_complex',
        '[0:v][1:v]concat=n=2:v=1:a=0,setpts=PTS+3/TB[v]', '-map', '[v]', '-c:v', 'ffv1',
        str(original),
    ], check=True, capture_output=True, timeout=10)
    original_bytes = original.read_bytes()
    assert world.client.get(path).json()['state'] == 'missing'
    assert world.client.get(f'{path}/video').status_code == 404


    with world.client as client:
        assert client.post(path).status_code == 202
        deadline = time.monotonic() + 12
        while (status := client.get(path).json())['state'] == 'preparing' and time.monotonic() < deadline:
            time.sleep(.04)
        assert status == {'state': 'ready', 'originalCached': True, 'durationMs': 2000}
        assert client.head(f'{path}/video').headers['content-type'] == 'video/mp4'
        ranged = client.get(f'{path}/video', headers={'Range': 'bytes=0-15'})
        assert ranged.status_code == 206
        assert len(ranged.content) == 16
        assert ranged.headers['cache-control'] == 'private, no-store'
        proxy = tmp_path / 'received.mp4'
        proxy.write_bytes(client.get(f'{path}/video').content)
        original_still = client.post(f'/api/assets/{asset}/frame', params={'ms': 1100})
        assert original_still.status_code == 200
        proxy_still = extract_frame(proxy, 1100, tmp_path / 'proxy.jpg')
        for payload in (BytesIO(original_still.content), proxy_still):
            with Image.open(payload) as still:
                red, _, blue = still.convert('RGB').getpixel((16, 16))
                assert blue > red * 1.5

        client.cookies.clear()
        for request in (client.get, client.post):
            assert request(path).status_code == 401
        assert client.get(f'{path}/video').status_code == 401
        assert client.head(f'{path}/video').status_code == 401

    assert original.read_bytes() == original_bytes
    original.write_bytes(original_bytes + b'different')
    world.login()
    assert world.client.get(path).json()['state'] == 'missing'
    assert world.client.get(f'{path}/video').status_code == 404


def test_compatibility_uses_one_shared_slot_and_recovers_after_timeout(tmp_path, monkeypatch, tiny_video):
    content = compatibility.OriginalContent.from_path(tiny_video, None)
    key, other_key = content.key(uuid4()), content.key(uuid4())
    root = tmp_path / 'proxies'
    first, restarted = (compatibility.CompatibilityPreviews(root) for _ in range(2))
    entered, release = threading.Event(), threading.Event()
    encoder = compatibility._encode
    calls = []

    def encode(original, output, size_limit, timeout, lock):
        calls.append(output)
        if len(calls) == 1:
            output.write_bytes(b'incomplete')
            entered.set()
            assert release.wait(4)
            raise subprocess.TimeoutExpired('ffmpeg', timeout)
        encoder(original, output, size_limit, timeout, lock)

    monkeypatch.setattr(compatibility, '_encode', encode)

    def settled(cache):
        deadline = time.monotonic() + 6
        while (state := cache.status(content, key, prepare=False))['state'] == 'preparing' and time.monotonic() < deadline:
            time.sleep(.02)
        return state

    root.mkdir()
    (root / f'{key}.part').write_bytes(b'orphan')
    assert restarted.status(content, key, prepare=False)['state'] == 'failed'
    assert first.status(content, key, prepare=True)['state'] == 'preparing'
    try:
        assert entered.wait(4)
        assert restarted.status(content, key, prepare=True)['state'] == 'preparing'
        assert restarted.prepared(key) is None
        assert restarted.status(content, other_key, prepare=True)['state'] == 'busy'
        assert len(calls) == 1
    finally:
        release.set()
    assert settled(first) == {'state': 'failed', 'originalCached': True, 'error': '兼容预览准备超时，请重试。'}
    assert not list(root.glob('*.part'))
    assert restarted.status(content, key, prepare=True)['state'] == 'preparing'
    assert settled(first)['state'] == 'ready'
    assert len(calls) == 2
    fresh = compatibility.CompatibilityPreviews(root)
    assert fresh.status(content, key, prepare=False)['durationMs'] == 2000
    assert not list(root.glob('*.failed'))


def test_compatibility_rejects_size_limits_without_publishing_preview(tmp_path, tiny_video):
    content = compatibility.OriginalContent.from_path(tiny_video, None)
    key = content.key(uuid4())
    root = tmp_path / 'compatibility'
    too_large = compatibility.CompatibilityPreviews(root, max_original_bytes=1)
    assert too_large.status(content, key, prepare=True)['state'] == 'unavailable'
    assert not root.exists()

    small_cache = compatibility.CompatibilityPreviews(root, max_preview_bytes=2048, max_cache_bytes=1024)
    assert small_cache.status(content, key, prepare=True)['state'] == 'unavailable'
    assert small_cache.prepared(key) is None
