import asyncio
import os
import shutil
from contextlib import asynccontextmanager, nullcontext
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telethon import types, utils

from app.asset_fields import MemoryFieldStore
from app.assets_api import CacheDirLocator, OperatorAuth, memory_stores
from app.config import Settings
from app.intake import Media, MemoryIntakeStore, NewAsset, RelayEvent, SourceRef, forward_key
from app.telegram.original_access import ChannelChoice, ChannelFailure, OriginalAccess, read_telegram
from app.topics import Source, SourceRegistry


ACCOUNT = 'user:7'
RELAY = 22
RELAY_PEER = utils.get_peer_id(types.PeerChannel(RELAY))
DATA = b'abcdefghi'


def registered(*, ref=None, size=len(DATA)):
    store = MemoryIntakeStore()
    media = Media('video', '../../escape.mp4', size)
    if ref:
        item = store.register(NewAsset('source', media, ref=ref), 'forward', forward_key(ref))
        store.settle(item.receipt.id, 'sent', relay=(RELAY, 81))
    else:
        item = store.observe_relay(RelayEvent(RELAY, 81, media))
    return store, item.asset


class Telegram:
    def __init__(self, *, body=DATA, failure=None, **message_fields):
        self.body = body
        self.failure = failure
        self.message = SimpleNamespace(id=81, chat_id=RELAY_PEER, video=True, noforwards=False,
                                       document=SimpleNamespace(id=17, size=len(DATA), mime_type='video/mp4'))
        vars(self.message).update(message_fields)
        self.get_entity = AsyncMock(return_value='中转频道')
        self.get_messages = AsyncMock(return_value=self.message)
        self.downloads = 0

    def iter_download(self, document, *, offset, chunk_size, request_size, limit=None):
        assert document is self.message.document
        assert offset == 0 and chunk_size == request_size
        self.downloads += 1
        self.chunk_size = chunk_size
        return self

    async def __aiter__(self):
        if self.failure:
            raise self.failure
        for position in range(0, len(self.body), self.chunk_size):
            yield self.body[position:position + self.chunk_size]

    async def close(self):
        pass

    @asynccontextmanager
    async def session(self):
        yield self

    def reader(self, target, verified=None):
        return lambda: read_telegram(RELAY_PEER, target, verified, ACCOUNT, self.session, offset=0)


@pytest.mark.asyncio
async def test_registered_relay_video_becomes_one_original_for_preview_and_publish(tmp_path):
    from app.publish_jobs import FrozenEpisode, Original, Receipt
    from app.publish_runtime import PublishFiles
    from app.telegram.originals import cache_original, original_target

    store, asset = registered()
    cache = CacheDirLocator(tmp_path / 'media')
    target = original_target(store, SourceRegistry([]), RELAY, asset.id)
    telegram, save, probe = Telegram(), Mock(), Mock(return_value=1000)
    await cache_original(cache, telegram.reader(target), RELAY_PEER, target, None, save, probe=probe)
    receipt = save.call_args.args[0]
    assert receipt['size'] == len(DATA) and receipt['checksum'] == sha256(DATA).hexdigest()
    assert cache.path(asset.id).name == f'{asset.id}.mp4'
    assert set(cache.root.iterdir()) == {cache.path(asset.id), cache.root / '.download-quota.lock'}
    assert not (tmp_path / 'escape.mp4').exists()
    preview = await cache.locate(asset)
    async with preview.open_reader(2, 4) as reader:
        assert await reader.read(4) == DATA[2:6]
    files = PublishFiles(None, Settings('offline', tmp_path / 'attachments', media_cache_dir=cache.root))
    episode = FrozenEpisode(episode_id=uuid4(), asset_id=str(asset.id), number=1, title='测试', object_key='测试',
                            original=Original(ref=str(asset.id), version=f'intake:{asset.id}', size=len(DATA)))
    source_receipt = Receipt(data={key: receipt[key] for key in ('size', 'checksum', 'duration_ms')}
                             | {'source_version': episode.original.version})
    with files.original(episode, source_receipt=source_receipt) as stream:
        assert stream.read() == DATA
    await cache_original(cache, Telegram(failure=AssertionError('重复下载')).reader(target, receipt),
                         RELAY_PEER, target, receipt, save, probe=probe)
    assert save.call_count == probe.call_count == telegram.downloads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [ConnectionError('连接中断'), None])
async def test_failed_or_short_stream_leaves_no_playable_file_and_next_worker_can_recover(tmp_path, failure):
    from app.telegram.originals import CacheRejected, cache_original, original_target

    store, asset = registered()
    target = original_target(store, SourceRegistry([]), RELAY, asset.id)
    cache = CacheDirLocator(tmp_path)
    save = Mock()
    with pytest.raises(ChannelFailure):
        await cache_original(cache, Telegram(body=DATA[:4], failure=failure).reader(target), RELAY_PEER, target, None, save,
                             probe=Mock(return_value=1000))
    assert cache.path(asset.id) is None and not list(tmp_path.glob('*.part'))
    save.assert_not_called()
    await cache_original(CacheDirLocator(tmp_path), Telegram().reader(target), RELAY_PEER, target, None, save,
                         probe=Mock(return_value=1000))
    assert cache.path(asset.id).read_bytes() == DATA


@pytest.mark.asyncio
async def test_relay_permission_and_asset_binding_are_checked_before_downloading(tmp_path):
    from app.telegram.originals import CacheConflict, cache_original, original_target
    from app.telegram.runtime import SourceDenied

    store, asset = registered(ref=SourceRef(24, 6))
    source = Source('source', 'channel', '来源', 24, ACCOUNT)
    sources = SourceRegistry([source])
    unbound = SourceRegistry([Source('source', 'channel', '来源', 24)])
    for registry, relay in [(SourceRegistry([]), RELAY), (unbound, RELAY), (sources, 23)]:
        with pytest.raises((CacheConflict, SourceDenied)):
            original_target(store, registry, relay, asset.id)
    target = original_target(store, sources, RELAY, asset.id)
    for message in [dict(noforwards=True), dict(chat_id=utils.get_peer_id(types.PeerChannel(23))), dict(id=82)]:
        telegram = Telegram(**message)
        with pytest.raises((SourceDenied, ChannelFailure)):
            await cache_original(CacheDirLocator(tmp_path), telegram.reader(target), RELAY_PEER, target, None, Mock(),
                                 probe=Mock(return_value=1000))
        assert telegram.downloads == 0
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_restart_after_verification_reuses_staging_and_recovers_missing_final(tmp_path, monkeypatch):
    from app.telegram import originals

    store, asset = registered()
    cache = CacheDirLocator(tmp_path)
    target = originals.original_target(store, SourceRegistry([]), RELAY, asset.id)
    save, probe = Mock(), Mock(return_value=1000)
    with monkeypatch.context() as patch:
        patch.setattr(originals.os, 'link', Mock(side_effect=OSError('模拟落盘前中断')))
        with pytest.raises(OSError):
            await originals.cache_original(cache, Telegram().reader(target), RELAY_PEER, target, None, save, probe=probe)
    verified = save.call_args.args[0]
    assert cache.path(asset.id) is None and (tmp_path / f'.{asset.id}.part').read_bytes() == DATA
    telegram = Telegram(failure=AssertionError('暂存已通过核验，无需重下'))
    await originals.cache_original(cache, telegram.reader(target, verified), RELAY_PEER, target, verified, save, probe=probe)
    assert telegram.downloads == 0 and cache.path(asset.id).read_bytes() == DATA
    cache.path(asset.id).unlink()
    with pytest.raises(originals.CacheConflict):
        await originals.cache_original(cache, Telegram(body=b'123456789').reader(target, verified),
                                       RELAY_PEER, target, verified, save, probe=probe)
    assert cache.path(asset.id) is None
    await originals.cache_original(cache, Telegram().reader(target, verified), RELAY_PEER, target, verified, save, probe=probe)
    assert cache.path(asset.id).read_bytes() == DATA


@pytest.mark.asyncio
async def test_original_worker_serializes_download_and_requeues_busy_asset(tmp_path):
    from app.agent_entry import work_original

    store, asset = registered()
    jobs = Mock()
    jobs.lock_asset.side_effect = [True, False]
    jobs.frozen_identity.return_value = None
    old = dict(asset_id=asset.id, verified=None, attempts=1)
    new = dict(asset_id=asset.id, verified=None, attempts=2)
    started, complete = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def open_user(db, account):
        assert account == ACCOUNT
        yield Telegram()

    async def fill(cache, open_media, relay, target, verified, save, *, check_lease, frozen, guard):
        assert target.asset.id == asset.id
        started.set()
        await complete.wait()

    registry = SourceRegistry([])
    access = OriginalAccess(None, ACCOUNT, open_user=open_user)
    args = (RELAY_PEER, registry, access, ChannelChoice(), CacheDirLocator(tmp_path))
    kwargs = dict(store=store, fill=fill)
    task = asyncio.create_task(work_original(jobs, old, *args, **kwargs))
    await started.wait()
    await work_original(jobs, new, *args, **kwargs)
    assert jobs.finish.call_args.args[:2] == (new, 'queued')
    complete.set()
    await task
    assert jobs.finish.call_args.args[:2] == (old, 'ready')


@pytest.mark.asyncio
async def test_lost_lease_cannot_expose_staging_and_symlink_is_never_reused(tmp_path):
    from app.telegram.originals import CacheConflict, LeaseLost, cache_original, original_target

    store, asset = registered()
    cache = CacheDirLocator(tmp_path / 'media')
    target = original_target(store, SourceRegistry([]), RELAY, asset.id)
    save = Mock(side_effect=LeaseLost)
    with pytest.raises(LeaseLost):
        await cache_original(cache, Telegram().reader(target), RELAY_PEER, target, None, save, probe=Mock(return_value=1000))
    assert cache.path(asset.id) is None and set(cache.root.iterdir()) == {cache.root / '.download-quota.lock'}

    final = cache.root / f'{asset.id}.mp4'
    outside = tmp_path / 'outside.mp4'
    outside.write_bytes(DATA)
    try:
        final.symlink_to(outside)
    except OSError:
        pytest.skip('当前系统不允许创建测试用符号链接')
    assert cache.path(asset.id) is None
    with pytest.raises(CacheConflict):
        await cache_original(cache, Telegram().reader(target), RELAY_PEER, target, None, Mock(), probe=Mock(return_value=1000))
    assert outside.read_bytes() == DATA
    with pytest.raises(ValueError):
        cache.path('../outside')


def test_recovery_route_is_scoped_to_the_operator_and_authorized_asset(tmp_path, monkeypatch):
    from app.telegram import worker_api

    store, denied = registered(ref=SourceRef(45, 8))
    asset = store.observe_relay(RelayEvent(RELAY, 82, Media('video'), carries=SourceRef(46, 9))).asset
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_ACCOUNT_ID', '7')
    monkeypatch.setenv('WVB_TELEGRAM_RELAY', str(RELAY_PEER))
    monkeypatch.setattr(worker_api, 'PgIntakeStore', lambda conn: store)
    jobs = Mock()
    jobs.get.return_value = None
    jobs.frozen_identity.return_value = None
    jobs.recovery_request.side_effect = lambda _: nullcontext()
    jobs.request.return_value = dict(state='queued', error=None)
    monkeypatch.setattr(worker_api, 'PgOriginalJobs', lambda conn: jobs)
    cache = CacheDirLocator(tmp_path)
    app = FastAPI()
    token = 'operator-offline-fixture'
    app.include_router(worker_api.worker_router(lambda: nullcontext(None), SourceRegistry([]),
                                              operator=OperatorAuth(token).require, media_cache=cache))
    route = f'/api/assets/{asset.id}/original-cache'
    auth = {'Authorization': f'Bearer {token}'}
    with TestClient(app) as http:
        assert http.post(route).status_code == 401
        assert http.post(f'/api/assets/{denied.id}/original-cache', headers=auth).status_code == 403
        assert http.get(route, headers=auth).json()['state'] == 'missing'
        jobs.request.assert_not_called()
        restored = http.post(route, headers=auth)
        assert restored.status_code == 202 and restored.json()['state'] == 'queued'
        jobs.request.assert_called_once_with(asset.id)
        jobs.get.return_value = dict(state='ready', error=None)
        assert http.get(route, headers=auth).json()['state'] == 'missing'

        damaged = b'123456789'
        original = cache.candidates(asset.id)[0]
        original.write_bytes(damaged)
        assert http.get(route, headers=auth).json()['state'] == 'unverified'
        verified = dict(size=len(DATA), checksum=sha256(DATA).hexdigest(), extension='.mp4', relay=RELAY_PEER,
                        message_id=82, channel='bot')
        jobs.get.return_value['verified'] = verified
        status = http.get(route, headers=auth).json()
        assert status['state'] == 'corrupt' and '摘要' in status['error']
        assert status['verifiedChannel'] is None
        assert http.post(route, headers=auth).json()['state'] == 'queued'
        assert original.read_bytes() == damaged
        jobs.get.return_value.update(state='failed', error='模拟 Telegram 断连。')
        status = http.get(route, headers=auth).json()
        assert status['state'] == 'corrupt' and '模拟 Telegram 断连。' in status['error']

        # 即使当前缓存曾通过核验，也不可替换任何历史冻结原片已固定的字节。
        jobs.frozen_identity.return_value = dict(size=len(DATA), checksum='0' * 64)
        assert http.get(route, headers=auth).json()['state'] == 'blocked'
        calls = jobs.request.call_count
        assert http.post(route, headers=auth).json()['state'] == 'blocked'
        assert jobs.request.call_count == calls
        jobs.frozen_identity.return_value = dict(size=len(DATA), checksum=verified['checksum'])
        original.write_bytes(DATA)
        jobs.get.return_value.update(state='ready', error=None)
        assert http.post(route, headers=auth).json() == {'state': 'ready', 'error': None, 'verifiedChannel': 'bot'}
        assert jobs.request.call_count == calls


@pytest.mark.asyncio
@pytest.mark.parametrize('verified_before', [True, False])
async def test_repair_reuses_frozen_identity_and_preserves_same_size_damage(tmp_path, verified_before):
    from app.telegram.originals import CacheConflict, cache_original, original_target

    store, asset = registered()
    cache = CacheDirLocator(tmp_path)
    target = original_target(store, SourceRegistry([]), RELAY, asset.id)
    damaged = b'123456789'
    path = cache.candidates(asset.id)[0]
    path.write_bytes(damaged)
    expected = {'size': len(DATA), 'checksum': sha256(DATA).hexdigest()}
    verified = dict(expected, relay=RELAY_PEER, message_id=81, extension='.mp4') if verified_before else None
    save = Mock()
    probe = Mock(return_value=1000)

    with pytest.raises(CacheConflict):
        await cache_original(cache, Telegram(body=damaged).reader(target, verified), RELAY_PEER,
                             target, verified, save, probe=probe, frozen=expected)
    assert path.read_bytes() == damaged
    save.assert_not_called()
    assert list(tmp_path.glob(f'.{asset.id}.*.damaged')) == []

    await cache_original(cache, Telegram().reader(target, verified), RELAY_PEER,
                         target, verified, save, probe=probe, frozen=expected)
    assert path.read_bytes() == DATA
    archived, = tmp_path.glob(f'.{asset.id}.*.damaged')
    assert archived.read_bytes() == damaged
    assert save.call_args.args[0]['checksum'] == expected['checksum']


@pytest.mark.asyncio
async def test_legacy_file_is_never_blessed_by_size_alone(tmp_path):
    from app.telegram.originals import cache_original, original_target

    store, asset = registered()
    target = original_target(store, SourceRegistry([]), RELAY, asset.id)
    cache = CacheDirLocator(tmp_path)
    path = cache.candidates(asset.id)[0]
    damaged = b'123456789'
    path.write_bytes(damaged)
    save = Mock()
    telegram = Telegram(failure=ConnectionError('读回失败'))
    with pytest.raises(ChannelFailure):
        await cache_original(cache, telegram.reader(target), RELAY_PEER, target, None, save, probe=lambda _: 1000)
    save.assert_not_called()
    assert path.read_bytes() == damaged
    await cache_original(cache, Telegram().reader(target), RELAY_PEER, target, None, save, probe=lambda _: 1000)
    assert path.read_bytes() == DATA
    assert save.call_args.args[0]['checksum'] == sha256(DATA).hexdigest()
    retained, = tmp_path.glob(f'.{asset.id}.*.damaged')
    assert retained.read_bytes() == damaged


@pytest.mark.asyncio
async def test_repair_waits_for_reference_update_and_resumes_verified_staging(tmp_path, monkeypatch):
    from app.agent_entry import work_original
    from app.telegram import originals

    store, asset = registered()
    cache = CacheDirLocator(tmp_path)
    path = cache.candidates(asset.id)[0]
    damaged = b'123456789'
    path.write_bytes(damaged)
    frozen = {'size': len(DATA), 'checksum': sha256(DATA).hexdigest(), 'duration_ms': 1000}
    verified = dict(frozen, relay=RELAY_PEER, message_id=81, extension='.mp4')
    telegram, jobs = Telegram(), Mock()
    jobs.frozen_identity.return_value = frozen
    jobs.renew.return_value = jobs.verify.return_value = True
    locks = iter([False, True, True])
    jobs.promotion_lock.side_effect = lambda _: nullcontext(next(locks))
    job = dict(asset_id=asset.id, verified=verified, attempts=1)
    access = OriginalAccess(None, ACCOUNT, open_user=lambda *_: telegram.session())

    async def fill(*args, **kwargs):
        await originals.cache_original(*args, **kwargs, probe=lambda _: 1000)

    async def work():
        await work_original(jobs, job, RELAY_PEER, SourceRegistry([]), access, ChannelChoice(), cache, store=store,
                            fill=fill)

    await work()
    assert jobs.finish.call_args.args[1] == 'queued' and path.read_bytes() == damaged
    assert not list(tmp_path.glob('*.part'))
    jobs.verify.assert_not_called()

    with monkeypatch.context() as patch:
        patch.setattr(originals.os, 'replace', Mock(side_effect=PermissionError('模拟缓存路径暂时被占用')))
        await work()
    assert jobs.finish.call_args.args[1] == 'queued' and path.read_bytes() == damaged
    backup, = tmp_path.glob(f'.{asset.id}.*.damaged')
    assert backup.read_bytes() == damaged
    staging = tmp_path / f'.{asset.id}.part'
    assert staging.read_bytes() == DATA

    await work()
    assert jobs.finish.call_args.args[1] == 'ready' and path.read_bytes() == DATA
    assert backup.read_bytes() == damaged and not staging.exists()
    assert list(tmp_path.glob(f'.{asset.id}.*.damaged')) == [backup] and telegram.downloads == 2


def test_frozen_evidence_uses_successful_source_identity_for_earlier_snapshot():
    from app.media_preview.original import OriginalEvidenceConflict, expected_original
    from app.telegram.jobs import PgOriginalJobs

    _, asset = registered()
    ref = str(asset.id)
    version = f'intake:{ref}'
    older = dict(asset_id=ref, source_version=version, original_ref=ref, original={'ref': ref, 'version': version},
                 receipt_size=None, receipt_checksum=None, receipt_duration_ms=None, receipt_version=None)
    conn = Mock()
    rows = conn.execute.return_value.fetchall
    rows.return_value = [older]
    jobs = PgOriginalJobs(conn)
    with pytest.raises(OriginalEvidenceConflict, match='缺少可核对的摘要'):
        expected_original(None, jobs.frozen_identity(asset.id))
    proof = dict(size=len(DATA), checksum=sha256(DATA).hexdigest(), duration_ms=1000)
    source = dict(older, receipt_size=proof['size'], receipt_checksum=proof['checksum'],
                  receipt_duration_ms=proof['duration_ms'], receipt_version=version)
    rows.return_value = [older, source]
    assert expected_original(None, jobs.frozen_identity(asset.id)) == proof
    assert conn.execute.call_args.args[1] == (ref, ref)
    rows.return_value = [source, dict(source, receipt_checksum='0' * 64)]
    with pytest.raises(OriginalEvidenceConflict, match='不一致'):
        jobs.frozen_identity(asset.id)


def test_official_preview_compatibility_and_frames_reject_corrupt_or_unverified_files(tmp_path, monkeypatch):
    from app import assets_api
    from app.intake import PgIntakeStore
    from app.media_preview import create_preview_router

    memory, asset = registered()

    class Intake(PgIntakeStore):
        asset = staticmethod(memory.asset)

    jobs = Mock()
    jobs.frozen_identity.return_value = None
    jobs.get.return_value = {'state': 'ready', 'verified': None}
    monkeypatch.setattr(assets_api, 'PgOriginalJobs', lambda _: jobs)
    frame = Mock(return_value=b'jpeg')
    monkeypatch.setattr(assets_api, 'frame_jpeg', frame)
    remote = Mock(locate=AsyncMock(side_effect=AssertionError('不得读取其他版本')))
    cache = CacheDirLocator(tmp_path / 'media')
    cache.root.mkdir()
    path = cache.candidates(asset.id)[0]
    path.write_bytes(b'123456789')
    token = 'operator-offline-fixture'
    w = assets_api.AssetsWiring(memory_stores(Intake(None), MemoryFieldStore()), 'postgres', SourceRegistry([]),
                                OperatorAuth(token), cache, {}, remote_preview=remote)
    app = FastAPI()
    app.include_router(assets_api.create_assets_router(w))
    authorize, resolve = assets_api.preview_hooks(w)
    app.include_router(create_preview_router(authorize=authorize, resolve_media=resolve))
    route = f'/api/assets/{asset.id}'
    auth = {'Authorization': f'Bearer {token}', 'Range': 'bytes=1-2'}
    with TestClient(app) as http:
        response = http.get(route + '/preview', headers=auth)
        assert response.status_code == 409 and response.headers['x-wvb-preview-state'] == 'original-unverified'
        verified = dict(size=len(DATA), checksum=sha256(DATA).hexdigest(), extension='.mp4')
        jobs.get.return_value['verified'] = verified
        response = http.get(route + '/preview', headers=auth)
        assert response.status_code == 409 and response.headers['x-wvb-preview-state'] == 'original-corrupt'
        assert http.post(route + '/preview/compatibility', headers=auth).json()['state'] == 'original-corrupt'
        assert http.get(route + '/preview/compatibility/video', headers=auth).status_code == 404
        assert http.post(route + '/frame?ms=0', headers=auth).status_code == 409
        frame.assert_not_called()
        path.write_bytes(DATA)
        response = http.get(route + '/preview', headers=auth)
        assert response.status_code == 206 and response.content == DATA[1:3]
        assert http.post(route + '/frame?ms=0', headers=auth).content == b'jpeg'
        old = path.stat()
        path.write_bytes(b'123456789')
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        assert http.get(route + '/preview', headers=auth).headers['x-wvb-preview-state'] == 'original-corrupt'
        jobs.frozen_identity.return_value = {'size': len(DATA), 'checksum': '0' * 64}
        assert http.get(route + '/preview', headers=auth).headers['x-wvb-preview-state'] == 'original-blocked'
    remote.locate.assert_not_called()


@pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='需要 FFmpeg 和 FFprobe')
def test_real_video_bytes_are_usable_by_range_frame_and_publish_source(tmp_path, monkeypatch):
    from app import publish_runtime
    from app.main import create_app
    from app.publish_jobs import FrozenEpisode
    from app.publish_runtime import PublishFiles
    from app.telegram.originals import cache_original, original_target

    original = Path(__file__).resolve().parents[2] / 'src' / 'media' / 'river.webm'
    body = original.read_bytes()
    store, asset = registered(size=len(body))
    cache = CacheDirLocator(tmp_path / 'media')
    settings = Settings('offline', tmp_path / 'attachments', operator_token='operator-offline-fixture',
                        media_cache_dir=cache.root)
    monkeypatch.setenv('WVB_SOURCES', '[]')
    tg = Telegram(body=body, document=SimpleNamespace(id=17, size=len(body), mime_type='video/webm'))
    target = original_target(store, SourceRegistry([]), RELAY, asset.id)
    save = Mock()
    asyncio.run(cache_original(cache, tg.reader(target), RELAY_PEER, target, None, save))
    saved = save.call_args.args[0]
    assert saved['extension'] == '.webm'

    app = create_app(settings, stores=memory_stores(store, MemoryFieldStore()))
    auth = {'Authorization': f'Bearer {settings.operator_token}'}
    with TestClient(app) as http:
        route = f'/api/assets/{asset.id}'
        response = http.get(route + '/preview', headers={**auth, 'Range': 'bytes=2-5'})
        assert response.status_code == 206 and response.content == body[2:6]
        frame = http.post(route + '/frame', params={'ms': 500}, headers=auth)
        assert frame.status_code == 200 and frame.content.startswith(b'\xff\xd8\xff')

    monkeypatch.setattr(publish_runtime, 'PgIntakeStore', lambda conn: store)
    monkeypatch.setattr(publish_runtime, 'PgOriginalJobs', lambda conn: SimpleNamespace(
        get=lambda asset_id: {'state': 'ready', 'verified': saved}, frozen_identity=lambda asset_id: None))
    draft = SimpleNamespace(episodes=[SimpleNamespace(asset=str(asset.id))])
    frozen = publish_runtime.originals_for(None, draft)[str(asset.id)]
    assert frozen.checksum == saved['checksum'] and frozen.size == len(body)
    episode = FrozenEpisode(episode_id=uuid4(), asset_id=str(asset.id), number=1, title='测试', object_key='测试',
                            original=frozen)
    files = PublishFiles(None, settings)
    verified = files.source(episode).data
    assert verified['checksum'] == sha256(body).hexdigest() and verified['duration_ms'] >= 500
