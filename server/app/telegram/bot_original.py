"""仅供内部进程访问的 Bot 原片读取。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from fastapi import APIRouter, Query, Request, Response

from ..media_preview import _PreviewRequest
from ..media_preview.telegram import RangeReader
from .original_access import BLOCK_SIZE, ChannelFailure, MediaIdentity, bot_failure
from .originals import CacheRejected, ProtectedOriginal, RelayLocatorMissing
from .runtime import SourceDenied, user_id

PATH = '/internal/telegram-original/{asset_id}'
PERMISSIONS = '/internal/telegram-original-permissions'


class BotOriginalClient:
    def __init__(self, socket):
        self.socket = socket

    def _client(self):
        return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=self.socket, trust_env=False),
                                 trust_env=False, timeout=25, base_url='http://bot-socket')

    async def permissions(self):
        if not self.socket:
            raise bot_failure('offline')
        try:
            async with self._client() as client:
                response = await client.get(PERMISSIONS)
                if response.status_code != 200:
                    raise bot_failure(response.headers.get('X-WVB-Bot-Error', 'offline'))
                data = response.json()
                bot_id = user_id(f"user:{data['id']}")
                if not bot_id or any(type(data[key]) is not bool for key in ('canPost', 'canEditOthers')):
                    raise ValueError
                return {'id': str(bot_id), 'canPost': data['canPost'], 'canEditOthers': data['canEditOthers']}
        except httpx.ConnectError as exc:
            raise bot_failure('offline') from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise bot_failure('upstream') from exc

    @asynccontextmanager
    async def open(self, target, verified, *, offset=None, blocks=None):
        if not self.socket:
            raise bot_failure('offline')
        path = PATH.format(asset_id=target.asset.id)
        params = {'message': target.message_id}
        if offset is not None:
            params['offset'] = offset
        if blocks is not None:
            params['blocks'] = blocks
        try:
            async with self._client() as client:
                async with client.stream('HEAD' if offset is None else 'GET', path,
                                         params=params) as response:
                    if response.status_code != 200:
                        retry = response.headers.get('Retry-After', '')
                        delay = int(retry) if retry.isascii() and retry.isdecimal() and len(retry) < 10 else None
                        raise bot_failure(response.headers.get('X-WVB-Bot-Error', 'offline'), retry_after=delay)
                    try:
                        media = MediaIdentity(int(response.headers['X-WVB-Document']), int(response.headers['X-WVB-Size']),
                                              response.headers['Content-Type'], 'bot')
                    except (ValueError, KeyError) as exc:
                        raise bot_failure('upstream') from exc
                    if (not media.document_id or media.size <= 0 or
                            target.asset.media.size_bytes not in (None, 0, media.size) or
                              (verified and (media.size != verified.get('size', media.size) or
                                           verified.get('document_id', media.document_id) != media.document_id))):
                        raise bot_failure('changed')
                    yield media, response.aiter_bytes(chunk_size=BLOCK_SIZE)
        except httpx.ConnectError as exc:
            raise bot_failure('offline') from exc
        except httpx.HTTPError as exc:
            raise bot_failure('upstream') from exc


def _error(code, status, delay=None):
    headers = {'X-WVB-Bot-Error': code, 'Cache-Control': 'no-store'}
    if delay is not None:
        headers['Retry-After'] = str(delay)
    return Response(status_code=status, headers=headers)


def original_router(load_target, open_media, permissions):
    router = APIRouter()

    @router.get(PERMISSIONS, include_in_schema=False)
    async def read_permissions():
        try:
            return await permissions()
        except ChannelFailure as exc:
            return _error(exc.code, 503, exc.retry_after)

    @router.api_route(PATH, methods=['HEAD', 'GET'], include_in_schema=False)
    async def read_original(asset_id: UUID, request: Request, message: int = Query(gt=0, lt=2**31),
                            offset: int = Query(default=0, ge=0, lt=2**63),
                            blocks: int | None = Query(default=None, gt=0, lt=2**63)):
        if offset % BLOCK_SIZE or (request.method == 'HEAD' and (offset or blocks is not None)):
            return _error('file', 416)

        class InternalResponse(Response):
            async def __call__(self, scope, receive, send):
                started = False
                try:
                    target, verified = await load_target(asset_id)
                    if target.message_id != message:
                        raise RelayLocatorMissing('中转回执已变更。')
                    head = request.method == 'HEAD'
                    async with open_media(target, verified, offset=None if head else offset, blocks=blocks) as (media, chunks):
                        if offset >= media.size:
                            await _error('file', 416)(scope, receive, send)
                            return
                        length = min(media.size - offset, blocks * BLOCK_SIZE) if blocks else media.size - offset
                        mime = media.mime if media.mime in ('video/mp4', 'video/x-m4v', 'video/webm', 'video/quicktime',
                                                             'video/x-matroska') else 'application/octet-stream'
                        response = Response(headers={'X-WVB-Document': str(media.document_id), 'X-WVB-Size': str(media.size),
                                                     'Content-Length': str(length), 'Cache-Control': 'no-store'}, media_type=mime)
                        if head:
                            await response(scope, receive, send)
                            return
                        reader = RangeReader(chunks, 0, length, media.size - offset)
                        await reader.load()
                        await send({'type': 'http.response.start', 'status': 200, 'headers': response.raw_headers})
                        started = True
                        remaining = length
                        while remaining:
                            chunk = await reader.read(BLOCK_SIZE)
                            remaining -= len(chunk)
                            await send({'type': 'http.response.body', 'body': chunk, 'more_body': bool(remaining)})
                except (CacheRejected, LookupError, RelayLocatorMissing):
                    if started:
                        raise
                    await _error('locator', 409)(scope, receive, send)
                except ProtectedOriginal:
                    if started:
                        raise
                    await _error('protected', 403)(scope, receive, send)
                except SourceDenied:
                    if started:
                        raise
                    await _error('permission', 403)(scope, receive, send)
                except (ChannelFailure, OSError) as exc:
                    if started:
                        raise OSError('Bot 的中转流已中断。') from exc
                    await _error(getattr(exc, 'code', 'upstream'), 502,
                                 getattr(exc, 'retry_after', None))(scope, receive, send)

        async def prepare():
            return InternalResponse()

        return _PreviewRequest(prepare)

    return router
