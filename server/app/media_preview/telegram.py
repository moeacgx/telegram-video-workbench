"""通过服务端已登记的 Telegram 中转消息读取视频原片。"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager

import anyio
from fastapi import HTTPException

from ..telegram.original_access import BLOCK_SIZE, ChannelFailure
from ..telegram.originals import CacheRejected
from ..telegram.runtime import SourceDenied
from ..playback_trace import record
from . import PreviewMedia

_PLAYABLE_TYPES = {'video/mp4': 'video/mp4', 'video/x-m4v': 'video/mp4', 'video/webm': 'video/webm'}


@contextmanager
def preview_errors():
    try:
        yield
    except CacheRejected as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, '没有可预览的素材') from exc
    except SourceDenied as exc:
        raise HTTPException(403, str(exc)) from exc
    except ChannelFailure as exc:
        status = {'permission': 403, 'locator': 403, 'limited': 429, 'busy': 503, 'offline': 503,
                  'changed': 409, 'unsupported': 422, 'file': 422, 'cdn': 422}.get(exc.code, 502)
        headers = {'Retry-After': str(exc.retry_after)} if exc.retry_after else {}
        if exc.account_busy:
            headers['X-WVB-Preview-State'] = 'account-busy'
        raise HTTPException(status, str(exc), headers=headers) from exc
    except OSError as exc:
        raise HTTPException(502, '读取中转视频失败。') from exc


class RangeReader:
    def __init__(self, chunks, skip: int, length: int, source_remaining: int):
        self._chunks = aiter(chunks)
        self._skip = skip
        self._remaining = length
        self._source_remaining = source_remaining
        self._buffer = memoryview(b'')

    async def load(self) -> None:
        chunk = await anext(self._chunks, b'')
        if len(chunk) != min(BLOCK_SIZE, self._source_remaining):
            raise ChannelFailure('file', '中转分块的字节数与原片大小不符。')
        self._source_remaining -= len(chunk)
        self._buffer = memoryview(chunk)[self._skip:self._skip + self._remaining]
        self._skip = 0

    async def read(self, limit: int) -> bytes:
        if limit <= 0 or not self._remaining:
            return b''
        if not self._buffer:
            await self.load()
        count = min(limit, len(self._buffer))
        data = bytes(self._buffer[:count])
        self._buffer = self._buffer[count:]
        self._remaining -= count
        return data


class TelegramPreviewLocator:
    kind = 'telegram'

    def __init__(self, relay, load_target, access):
        self._relay = relay
        self._load_target = load_target
        self._access = access

    async def locate(self, asset) -> PreviewMedia:
        with preview_errors():
            target, verified, choice = await anyio.to_thread.run_sync(self._load_target, asset.id)
            channels = self._access.candidates(choice, target)
            identity, channels = await self._access.metadata(channels, self._relay, target, verified)
            if identity.mime not in _PLAYABLE_TYPES:
                if target.source is not None:
                    raise CacheRejected('来源视频格式无法直接播放，兼容预览需要已确认的中转原片。')
                raise HTTPException(415, '该视频容器暂不支持直接预览。')

        @asynccontextmanager
        async def open_reader(start: int, length: int):
            if not 0 <= start < identity.size or not 0 < length <= identity.size - start:
                raise ValueError('预览区间超出原片大小。')
            with preview_errors():
                current, verified, current_choice = await anyio.to_thread.run_sync(self._load_target, asset.id)
                if current != target or current_choice != choice:
                    raise CacheRejected('该视频的消息定位或读取通道已变更，请重新加载预览。')
                offset, skip = start - start % BLOCK_SIZE, start % BLOCK_SIZE
                count = (skip + length + BLOCK_SIZE - 1) // BLOCK_SIZE

                async def prepare(chunks):
                    reader = RangeReader(chunks, skip, length, identity.size - offset)
                    await reader.load()
                    record('first-block')
                    return reader

                async with self._access.stream(channels, self._relay, current, verified, identity,
                                               offset, count, prepare) as reader:
                    yield reader

        return PreviewMedia(identity.size, _PLAYABLE_TYPES[identity.mime], open_reader)
