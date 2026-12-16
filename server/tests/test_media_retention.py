import os
import time
from contextlib import nullcontext
from uuid import UUID, uuid4

import pytest

from app.assets_api import CacheDirLocator
from app.media_preview.compatibility import CompatibilityPreviews
from app.media_preview.retention import RETENTION_SECONDS
from app.telegram.originals import CacheRejected, cache_original, original_target
from app.topics import SourceRegistry
from tests.test_telegram_original_cache import DATA, RELAY, RELAY_PEER, Telegram, registered


@pytest.mark.parametrize('available_id, shares_lock', [(2, False), (8, True)], ids=['independent-lock', 'shared-lock-slot'])
def test_offline_proxy_reclamation_keeps_active_pending_and_unrecoverable_media(tmp_path, available_id, shares_lock):
    cache = CompatibilityPreviews(tmp_path, max_cache_bytes=20, max_preview_bytes=9)
    age = time.time() - RETENTION_SECONDS - 100
    # 素材 1 和 8 的代理占用同一锁槽，素材 2、3、4 各用独立槽。
    active, pending, unproven, available = [
        tmp_path / f'{UUID(int=asset_id)}-{"a" * 64}-1000.mp4' for asset_id in (1, 3, 4, available_id)
    ]
    for path in (active, pending, unproven, available):
        path.write_bytes(b'1234')
        os.utime(path, (age, age))

    def proof(path):
        return nullcontext(path in (active, available))

    with cache.try_read(active), cache.try_read(active):
        assert not cache._reserve_space(proof)
        assert active.is_file() and pending.is_file() and unproven.is_file()
        assert available.exists() == shares_lock

    assert cache._reserve_space(proof)
    assert not active.exists()
    assert not available.exists()
    assert pending.read_bytes() == unproven.read_bytes() == b'1234'


@pytest.mark.asyncio
async def test_offline_original_quota_never_reclaims_an_existing_original(tmp_path):
    cache = CacheDirLocator(tmp_path, max_cache_bytes=len(DATA))
    existing = tmp_path / f'{uuid4()}.mp4'
    existing.write_bytes(DATA)
    os.utime(existing, (1, 1))
    intake, asset = registered()
    target = original_target(intake, SourceRegistry([]), RELAY, asset.id)

    with pytest.raises(CacheRejected, match='原片缓存配额不足'):
        await cache_original(cache, Telegram().reader(target), RELAY_PEER, target, None, pytest.fail)

    assert existing.read_bytes() == DATA
    assert cache.path(asset.id) is None
    assert not list(tmp_path.glob('*.part'))

    staging = tmp_path / f'.{asset.id}.part'
    staging.write_bytes(b'unverified')
    with pytest.raises(CacheRejected, match='无法核验的原片暂存文件'):
        await cache_original(cache, Telegram().reader(target), RELAY_PEER, target, None, pytest.fail)
    assert staging.read_bytes() == b'unverified'
