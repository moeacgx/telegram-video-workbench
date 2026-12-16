"""Authorized GET/HEAD video preview, wired by the host FastAPI application."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import AsyncContextManager, Protocol
from uuid import UUID

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, Response
from starlette.types import Receive, Scope, Send

__all__ = ['PreviewMedia', 'PreviewReader', 'create_preview_router']

_PATH = '/api/assets/{asset_id:uuid}/preview'
COMPATIBILITY_PATH = f'{_PATH}/compatibility'
_CACHE_CONTROL = 'private, no-store'
_BYTE_RANGE = re.compile(r'([0-9]*)-([0-9]*)')
_MEDIA_TYPE = re.compile(r'(?:video|audio)/[a-z0-9!#$%&\'*+.^_`|~-]+', re.IGNORECASE | re.ASCII)


class PreviewReader(Protocol):
    async def read(self, limit: int) -> bytes:
        """Return up to limit consecutive bytes and advance the reader's position."""
        ...


@dataclass(frozen=True, slots=True)
class PreviewMedia:
    """Metadata and a lazy reader factory for the same stable media representation.

    open_reader(start, length) opens a request-scoped async context for the
    half-open byte span [start, start + length). Its reader starts at start.
    The context owns the handle, Telegram iterator or cache lease; it must
    release them on exit and clean up partial acquisitions on failed entry.
    """

    size: int
    media_type: str
    open_reader: Callable[[int, int], AsyncContextManager[PreviewReader]]

    def __post_init__(self) -> None:
        if type(self.size) is not int or self.size < 0:
            raise ValueError('preview size must be a nonnegative byte count')


def _bounded_decimal(digits: str, ceiling: int) -> int:
    significant = digits.lstrip('0')
    # HTTP permits arbitrarily long decimal offsets. Saturate instead of
    # converting a client-controlled, arbitrarily large integer.
    if len(significant) > len(str(ceiling)):
        return ceiling
    return min(int(significant or '0'), ceiling)


def _single_range(fields: list[str], size: int) -> tuple[int, int] | None:
    """Return (start, exclusive stop), None for an ignored field, or raise for 416."""
    if not fields:
        return None
    if len(fields) != 1:
        raise ValueError('multiple Range fields are unsupported')

    unit, _, value = fields[0].strip(' \t').partition('=')
    if unit.lower() != 'bytes':
        return None
    match = _BYTE_RANGE.fullmatch(value)
    if not match or not any(match.groups()) or not size:
        raise ValueError('invalid or unsatisfiable byte range')

    first, last = match.groups()
    if not first:
        suffix = _bounded_decimal(last, size)
        if not suffix:
            raise ValueError('empty suffix range')
        return size - suffix, size

    start = _bounded_decimal(first, size)
    stop = min(_bounded_decimal(last, size) + 1, size) if last else size
    if start >= stop:
        raise ValueError('unsatisfiable byte range')
    return start, stop


def _private_error(exc: HTTPException) -> HTTPException:
    headers = {k: v for k, v in (exc.headers or {}).items() if k.lower() != 'cache-control'}
    return HTTPException(exc.status_code, exc.detail, headers={**headers, 'Cache-Control': _CACHE_CONTROL})


class _PreviewRequest(Response):
    def __init__(self, prepare: Callable[[], Awaitable[Response]]) -> None:
        super().__init__()
        self._prepare = prepare

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def stream() -> None:
            response = await self._prepare()
            await response(scope, receive, send)

        async def disconnected() -> None:
            while (await receive())['type'] != 'http.disconnect':
                pass

        # 单次取消会中断取流或连接建立，并让 Telegram 上下文的异步清理继续执行。
        streaming = asyncio.create_task(stream())
        watching = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((streaming, watching), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (streaming, watching):
                if not task.done():
                    task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(streaming, watching, return_exceptions=True)


class _PreviewStream(Response):
    def __init__(self, media: PreviewMedia, start: int, length: int, chunk_size: int,
                 status_code: int, headers: dict[str, str]) -> None:
        super().__init__(status_code=status_code, headers=headers)
        self._open_reader = media.open_reader
        self._start = start
        self._length = length
        self._chunk_size = chunk_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False
        try:
            async with self._open_reader(self._start, self._length) as reader:
                started = True
                await send({'type': 'http.response.start', 'status': self.status_code,
                            'headers': self.raw_headers})
                remaining = self._length
                while remaining:
                    limit = min(remaining, self._chunk_size)
                    chunk = await reader.read(limit)
                    if not chunk:
                        raise OSError('preview source ended before the advertised length')
                    if len(chunk) > limit:
                        raise OSError('preview source exceeded the bounded read size')
                    remaining -= len(chunk)
                    await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})
        except HTTPException as exc:
            if started:
                raise OSError('preview source became unavailable during the stream') from exc
            raise _private_error(exc) from exc
        await send({'type': 'http.response.body', 'body': b'', 'more_body': False})


def create_preview_router(
    *,
    authorize: Callable[[Request, UUID], Awaitable[bool]],
    resolve_media: Callable[[UUID], Awaitable[PreviewMedia | None]],
    chunk_size: int = 256 * 1024,
    path: str = _PATH,
) -> APIRouter:
    """Include before a catch-all static mount, without an additional /api prefix.

    authorize checks the session and asset permission on every request, before
    resolve_media may access metadata or a cache. Return True to allow, False
    for 403, or raise HTTPException (e.g. 401 with WWW-Authenticate). The resolver
    maps the server-side UUID to a playable local/cache or remote representation;
    None means absent. It must not hold reader resources open across requests.
    """
    if type(chunk_size) is not int or chunk_size <= 0:
        raise ValueError('chunk_size must be a positive integer')
    router = APIRouter()

    @router.get(path, response_class=Response)
    @router.head(path, response_class=Response)
    async def preview_asset(asset_id: UUID, request: Request) -> Response:
        return _PreviewRequest(lambda: prepare(asset_id, request))

    async def prepare(asset_id: UUID, request: Request) -> Response:
        try:
            if await authorize(request, asset_id) is not True:
                raise HTTPException(403, '无权预览此素材')
            media = await resolve_media(asset_id)
            if media is None:
                raise HTTPException(404, '没有可预览的素材')
        except HTTPException as exc:
            raise _private_error(exc) from exc

        headers = {'Accept-Ranges': 'bytes', 'Cache-Control': _CACHE_CONTROL,
                   'X-Content-Type-Options': 'nosniff'}
        start, stop, status = 0, media.size, 200
        # Range applies only to GET. Without validators we cannot match If-Range.
        if request.method == 'GET' and 'if-range' not in request.headers:
            try:
                selected = _single_range(request.headers.getlist('range'), media.size)
            except ValueError:
                headers['Content-Range'] = f'bytes */{media.size}'
                return Response(status_code=416, headers=headers)
            if selected is not None:
                start, stop = selected
                status = 206
                headers['Content-Range'] = f'bytes {start}-{stop - 1}/{media.size}'

        length = stop - start
        headers['Content-Length'] = str(length)
        # Source metadata can come from uploads; never serve active document types.
        headers['Content-Type'] = (media.media_type if _MEDIA_TYPE.fullmatch(media.media_type)
                                   else 'application/octet-stream')
        if request.method == 'HEAD' or not length:
            return Response(status_code=status, headers=headers)
        return _PreviewStream(media, start, length, chunk_size, status, headers)

    return router
