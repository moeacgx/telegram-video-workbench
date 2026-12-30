"""Admin-only native Telegram media thumbnails; no original-file or Bot transport."""
from __future__ import annotations

import asyncio
import json
import secrets
import subprocess
import time
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from telethon import errors, types, utils

from .. import telegram_application
from ..intake import PgIntakeStore, raw_chat_id
from .jobs import PgOriginalJobs
from .originals import preview_document, preview_target, relay_channel
from .protection import media_rejection
from .runtime import (AccountBusy, AccountUnavailable, SourceDenied, authorized_user,
                      resolve_source, source_topic, user_id)

MAX_BYTES = 128 * 1024
MAX_EDGE = 640
MAX_FULL_BYTES = 2 * 1024 * 1024
MAX_FULL_EDGE = 2560
FULL_CHUNK = 512 * 1024
PHOTO_SIZE_TYPES = ('s', 'm', 'x', 'y', 'w', 'a', 'b', 'c', 'd')
HEADERS = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
           'Cross-Origin-Resource-Policy': 'same-origin'}


def _jpeg(data, *, max_edge=MAX_EDGE, max_bytes=MAX_BYTES):
    # Check actual JPEG dimensions before delivering even an inline/cached preview.
    if not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9') or len(data) > max_bytes:
        return None
    pos = 2
    while pos + 9 < len(data) and data[pos] == 255:
        marker = data[pos + 1]
        length = int.from_bytes(data[pos+2:pos+4], 'big')
        if length < 2 or pos + 2 + length > len(data):
            break
        if marker in (192, 193, 194):
            if length >= 8 and all(0 < int.from_bytes(data[i:i+2], 'big') <= max_edge
                                   for i in (pos + 5, pos + 7)):
                return data
            break
        if marker == 218:
            break
        pos += length + 2
    return None


def _decodes(data, max_edge=MAX_EDGE, timeout=3):
    # Validate the scan as well as the JPEG header, once before persisting it.
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'pipe',
             '-f', 'mjpeg', '-threads', '1', '-max_pixels', str(max_edge**2), '-err_detect', 'explode',
             '-i', 'pipe:0', '-frames:v', '1', '-f', 'framehash', 'pipe:1'],
            input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and any(line.startswith(b'0,') for line in result.stdout.splitlines())


def _key(*fields):
    return sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()


def _media_key(store, target, relay, revision):
    asset = target.asset
    ref = asset.ref
    message = target.message_id
    if target.source is None:
        # A confirmed title copy reuses the original document (TitleWorkflow.observe_copy).
        receipts = [r for r in store.receipts(asset.id) if r.status == 'sent' and r.relay
                    and r.relay[0] == utils.resolve_id(relay)[0]]
        if any(r.lane == 'titlecopy' and r.relay[1] == message for r in receipts):
            message = next((r.relay[1] for r in receipts if r.lane != 'titlecopy'), message)
    return _key(str(asset.id), revision, asset.generation, relay, message, asset.origin,
                (ref.chat_id, ref.message_id, ref.topic_id) if ref else None,
                target.source.id if target.source else None, target.source_account,
                asset.media.size_bytes, asset.media.duration_ms, asset.album.group_id if asset.album else None)


async def _thumbnail(tg, document, *, full=False):
    max_edge = MAX_FULL_EDGE if full else MAX_EDGE
    max_bytes = MAX_FULL_BYTES if full else MAX_BYTES
    sizes = getattr(document, 'thumbs', None) or getattr(document, 'sizes', None) or ()
    immediate = []
    candidates = []
    for size in sizes:
        if not isinstance(size, (types.PhotoSize, types.PhotoSizeProgressive, types.PhotoCachedSize)):
            continue
        if not (0 < size.w <= max_edge and 0 < size.h <= max_edge):
            continue
        if isinstance(size, types.PhotoCachedSize):
            data = _jpeg(size.bytes, max_edge=max_edge, max_bytes=max_bytes)
            if data:
                if not full:
                    return data
                immediate.append((size.w * size.h, data))
            continue
        # Progressive lengths are cumulative. Only request a complete, bounded still image.
        length = max(size.sizes, default=0) if isinstance(size, types.PhotoSizeProgressive) else size.size
        if size.type in PHOTO_SIZE_TYPES and 0 < length <= max_bytes:
            candidates.append((size, length))
    incomplete = False
    for size, length in sorted(candidates, key=lambda pair: pair[0].w * pair[0].h, reverse=True)[:3 if full else 2]:
        # Empty thumb_size would address the original. Never pass Document to a downloader.
        location_type = types.InputPhotoFileLocation if isinstance(document, types.Photo) else types.InputDocumentFileLocation
        location = location_type(id=document.id, access_hash=document.access_hash,
                                 file_reference=document.file_reference, thumb_size=size.type)
        if full:
            stream = tg.iter_download(location, dc_id=document.dc_id, request_size=FULL_CHUNK,
                                      file_size=length, limit=(length + FULL_CHUNK - 1) // FULL_CHUNK + 1)
            total, chunks = 0, []
            try:
                async for chunk in stream:
                    total += len(chunk)
                    if total > max_bytes:
                        break
                    chunks.append(chunk)
            except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError,
                    errors.FileReferenceEmptyError, errors.FileIdInvalidError):
                incomplete = True
                break
            finally:
                await stream.close()
            data = b''.join(chunks)
            if total != length:
                incomplete = True
                continue
            if _jpeg(data, max_edge=max_edge, max_bytes=max_bytes):
                return data
            continue
        stream = tg.iter_download(location, dc_id=document.dc_id, request_size=MAX_BYTES, limit=1)
        try:
            data = bytes(await anext(aiter(stream), b''))
        except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError,
                errors.FileReferenceEmptyError, errors.FileIdInvalidError):
            # All remote sizes share the reference; the verified message may still carry an inline JPEG.
            incomplete = True
            break
        finally:
            await stream.close()
        if len(data) != length:
            incomplete = True
        elif _jpeg(data):
            return data
    if immediate:
        return max(immediate, key=lambda pair: pair[0])[1]
    for size in sizes:
        if isinstance(size, types.PhotoStrippedSize) and 3 < len(size.bytes) <= 4096 and size.bytes[0] == 1:
            data = _jpeg(bytes(utils.stripped_photo_to_jpg(size.bytes)), max_edge=max_edge, max_bytes=max_bytes)
            if data:
                return data
    if incomplete:
        raise OSError('Incomplete thumbnail')
    return None


def _media_size(media):
    if not isinstance(media, types.Photo):
        return getattr(media, 'size', None)
    sizes = []
    for size in getattr(media, 'sizes', None) or ():
        if isinstance(size, (types.PhotoSize, types.PhotoCachedSize)):
            sizes.append(getattr(size, 'size', None) or len(getattr(size, 'bytes', b'')))
        elif isinstance(size, types.PhotoSizeProgressive):
            sizes.append(max(getattr(size, 'sizes', None) or (0,)))
        elif isinstance(size, types.PhotoStrippedSize):
            sizes.append(len(getattr(size, 'bytes', b'')))
    values = [value for value in sizes if type(value) is int and value > 0]
    return max(values, default=None)


def _asset_media(doc, asset, verified):
    if type(getattr(doc, 'id', None)) is not int or not doc.id:
        raise SourceDenied
    if asset.media.kind == 'photo':
        if not isinstance(doc, types.Photo):
            raise SourceDenied
        return doc
    if (type(getattr(doc, 'size', None)) is not int or doc.size <= 0
            or verified.get('document_id', doc.id) != doc.id
            or verified.get('size', doc.size) != doc.size):
        raise SourceDenied
    return doc


@dataclass(frozen=True)
class _History:
    owner: bytes
    source: object
    message: int
    topic: int | None
    document: int


def _put(cache, key, value, ttl, capacity):
    cache[key] = (time.monotonic() + ttl, value)
    cache.move_to_end(key)
    if len(cache) > capacity:
        cache.popitem(last=False)


def _get(cache, key):
    if key in cache:
        expires, value = cache[key]
        if expires > time.monotonic():
            cache.move_to_end(key)
            return value
        del cache[key]
    raise KeyError(key)


class Thumbnails:
    def __init__(self, db, registry, auth, *, open_user=authorized_user, media=None):
        self.db, self.registry, self.auth = db, registry, auth
        self.open_user = open_user
        self.media = media
        self.refresh_sources = None
        self.tickets, self.cache, self.cooldowns = OrderedDict(), OrderedDict(), OrderedDict()
        self.previews = OrderedDict()
        self.slots = asyncio.Semaphore(2)
        self.accounts = set()
        self.router = APIRouter(prefix='/api/telegram/thumbnails')
        self.router.add_api_route('/history/{key}', self.history, methods=['GET'])
        self.router.add_api_route('/assets/{asset_id}', self.asset, methods=['GET'])

    def history_issuer(self, request, source):
        try:
            owner = self.auth.session_owner(request)
        except HTTPException:
            return lambda message: None  # Operator-only history clients receive no image tickets.

        def issue(message):
            media = getattr(message, 'document', None) or getattr(message, 'photo', None)
            thumbs = getattr(media, 'thumbs', None) or getattr(media, 'sizes', None)
            if not media or media_rejection(message) or not thumbs:
                return None
            key = secrets.token_urlsafe(24)
            item = _History(owner, source, message.id, source_topic(source, message), media.id)
            _put(self.tickets, key, item, 900, 4096)
            return key
        return issue

    def _sessions(self, conn, accounts):
        found = []
        for account in dict.fromkeys(accounts):
            if user_id(account) is None:
                continue
            row = conn.execute("SELECT updated_at FROM account_sessions WHERE account_key=%s AND kind='user' "
                               "AND session_status IS DISTINCT FROM 'invalid'", (account,)).fetchone()
            if row:
                found.append((account, row['updated_at']))
        if not found:
            raise LookupError
        return tuple(found)

    async def history(self, request: Request, key: str):
        owner = self.auth.session_owner(request)

        def resolve(conn=None):
            item = _get(self.tickets, key)
            source = self.registry.get(item.source.id)
            if (owner != item.owner or source != item.source or
                    source.topic_id not in (None, 'all', str(item.topic))):
                raise LookupError
            with self.db() as conn:
                sessions = self._sessions(conn, [source.account])

            async def document(tg):
                peer = await resolve_source(tg, source)
                marked = utils.get_peer_id(peer)
                if not isinstance(peer, (types.Channel, types.Chat)) or raw_chat_id(marked) != raw_chat_id(source.peer):
                    raise SourceDenied
                if source.peer < 0 and marked != source.peer:
                    raise SourceDenied
                msg = await tg.get_messages(peer, ids=item.message)
                if (not msg or msg.id != item.message or msg.chat_id != marked or media_rejection(msg, peer)
                        or source_topic(source, msg) != item.topic):
                    raise SourceDenied
                media = getattr(msg, 'document', None) or getattr(msg, 'photo', None)
                if not media or media.id != item.document:
                    raise SourceDenied
                if getattr(media, 'mime_type', '').startswith('video/') or getattr(msg, 'video', False):
                    return media
                if getattr(msg, 'photo', None):
                    return media
                raise SourceDenied
            return item, sessions, document

        return await self._serve(request, owner, resolve)

    async def asset(self, request: Request, asset_id: UUID, variant: Literal['grid', 'full'] = 'grid'):
        owner = self.auth.session_owner(request)
        full = variant == 'full'

        # 本地合并生成的视频直接从本地原片缓存截帧生成缩略图，不依赖 Telegram。
        local_merged = await asyncio.to_thread(self._merged_thumbnail, asset_id, full)
        if local_merged is not None:
            if local_merged == b'':
                return Response(status_code=204, headers=HEADERS)
            return Response(local_merged, media_type='image/jpeg', headers=HEADERS)

        def resolve(conn):
            app = telegram_application.get()
            relay = relay_channel(int(app.relay))
            job = PgOriginalJobs(conn).get(asset_id)
            verified = (job and job['verified']) or {}
            store = PgIntakeStore(conn)
            target = preview_target(store, self.registry, relay, asset_id, verified=verified)
            if full and target.asset.media.kind != 'photo':
                raise LookupError
            active = conn.execute('SELECT cleanup_revision FROM intake_assets WHERE id=%s AND trashed_at IS NULL AND NOT retired',
                                  (asset_id,)).fetchone()
            if not active:
                raise LookupError
            accounts = ([target.source_account] if target.source is not None
                        else [app.relay_account, target.source_account])
            sessions = self._sessions(conn, accounts)
            media = _media_key(store, target, relay, active['cleanup_revision'])

            async def document(tg):
                return _asset_media(await preview_document(tg, relay, target), target.asset, verified)
            identity = (media, active['cleanup_revision'], target.message_id, target.source, target.collected_after,
                        target.copy_document_id, verified.get('document_id'), verified.get('size'))
            return identity, sessions, document

        return await self._serve(request, owner, resolve, asset_id, full=full)

    def _merged_thumbnail(self, asset_id: UUID, full: bool) -> bytes | None:
        from ..assets_api import CacheDirLocator
        from ..frames import NoFrameError, frame_jpeg
        with self.db() as conn:
            row = conn.execute(
                'SELECT origin, duration_ms, trashed_at, retired FROM intake_assets WHERE id=%s',
                (asset_id,),
            ).fetchone()
            if not row or row['origin'] != 'merged':
                return None
            if row['trashed_at'] is not None or row['retired'] or full:
                return b''
            cache_key = ('merged-thumb', str(asset_id))
            try:
                return _get(self.cache, cache_key)
            except KeyError:
                pass
            if not isinstance(self.media, CacheDirLocator):
                return b''
            path = self.media.path(asset_id)
            if path is None:
                return b''
            duration_ms = int(row['duration_ms'] or 0)
            target_ms = min(1000, duration_ms // 4) if duration_ms > 0 else 0
            try:
                data = frame_jpeg(path, target_ms)
            except (NoFrameError, ValueError, subprocess.SubprocessError, OSError):
                try:
                    data = frame_jpeg(path, 0)
                except (NoFrameError, ValueError, subprocess.SubprocessError, OSError):
                    return b''
            _put(self.cache, cache_key, data, 600, 256)
            return data

    @staticmethod
    def _cached(conn, asset_id, identity, sessions, *, full=False):
        table = 'asset_photo_previews' if full else 'asset_thumbnails'
        max_edge, max_bytes = (MAX_FULL_EDGE, MAX_FULL_BYTES) if full else (MAX_EDGE, MAX_BYTES)
        media, revision, _, _, _, copy_id, verified_id, size = identity
        row = conn.execute(f'''SELECT t.* FROM {table} t JOIN intake_assets a ON a.id=t.asset_id
            WHERE t.asset_id=%s AND t.media_key=%s AND a.cleanup_revision=%s
              AND a.trashed_at IS NULL AND NOT a.retired''', (asset_id, media, revision)).fetchone()
        if (not row or copy_id not in (None, row['document_id']) or verified_id not in (None, row['document_id'])
                or size not in (None, row['document_size'])
                or row['session_key'] not in {_key(a, stamp.timestamp()) for a, stamp in sessions}):
            raise KeyError(asset_id)
        data = bytes(row['jpeg'])
        if sha256(data).hexdigest() != row['digest'] or not _jpeg(data, max_edge=max_edge, max_bytes=max_bytes):
            raise KeyError(asset_id)
        return data

    @staticmethod
    def _save(conn, asset_id, identity, session, doc, data, *, full=False):
        table = 'asset_photo_previews' if full else 'asset_thumbnails'
        # Serialize only this short write with removal, never the Telegram request.
        with conn.transaction():
            if not conn.execute('''SELECT id FROM intake_assets WHERE id=%s AND cleanup_revision=%s
                    AND trashed_at IS NULL AND NOT retired FOR SHARE SKIP LOCKED''',
                                (asset_id, identity[1])).fetchone():
                raise AccountBusy
            conn.execute(f'''INSERT INTO {table}
                (asset_id,media_key,session_key,document_id,document_size,digest,jpeg)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (asset_id) DO UPDATE SET
                media_key=excluded.media_key, session_key=excluded.session_key,
                document_id=excluded.document_id, document_size=excluded.document_size,
                digest=excluded.digest, jpeg=excluded.jpeg''',
                (asset_id, identity[0], _key(session[0], session[1].timestamp()), doc.id, _media_size(doc),
                 sha256(data).hexdigest(), data))

    async def _load(self, sessions, document, *, full=False):
        from .listen import flood_wait_remaining, record_flood_wait
        limited_delay = 0

        def note_delay(delay):
            nonlocal limited_delay
            delay = max(1, int(delay))
            limited_delay = delay if not limited_delay else min(limited_delay, delay)

        for account, stamp in sessions:
            if account in self.accounts:
                raise AccountBusy
            remaining = flood_wait_remaining(account, db=self.db)
            if remaining > 0:
                note_delay(remaining + 1)
                continue
            try:
                until = _get(self.cooldowns, account)
            except KeyError:
                pass
            else:
                note_delay(until - time.monotonic() + 1)
                continue
            self.accounts.add(account)
            try:
                async with self.open_user(self.db, account) as tg:
                    doc = await document(tg)
                    return await _thumbnail(tg, doc, full=full), (account, stamp), doc
            except errors.FloodWaitError as exc:
                record_flood_wait(account, exc.seconds, db=self.db)
                delay = max(1, exc.seconds)
                _put(self.cooldowns, account, time.monotonic()+delay, delay, 128)
                note_delay(delay)
                continue
            except (AccountUnavailable, SourceDenied, errors.ForbiddenError):
                continue
            finally:
                self.accounts.discard(account)
        if limited_delay:
            raise HTTPException(429, headers={**HEADERS, 'Retry-After': str(limited_delay)})
        raise LookupError

    async def _serve(self, request, owner, resolve, asset_id=None, *, full=False):
        try:
            if not telegram_application.get().enabled:
                raise LookupError
            with (self.db() if asset_id else nullcontext()) as conn:
                data = await self._read(request, owner, resolve, asset_id, conn, full=full)
            if not data:
                return Response(status_code=204, headers=HEADERS)
            return Response(data, media_type='image/jpeg', headers=HEADERS)
        except AccountBusy:
            return Response(status_code=503, headers={**HEADERS, 'Retry-After': '1'})
        except (LookupError, ValueError, SourceDenied):
            return Response(status_code=404, headers=HEADERS)
        except (TimeoutError, errors.RPCError, OSError):
            return Response(status_code=502, headers=HEADERS)

    async def _read(self, request, owner, resolve, asset_id, conn, *, full=False):
        identity, sessions, document = resolve(conn)
        app = telegram_application.get()
        memory_key = (owner, app.revision, identity, sessions, 'full') if full else None
        if asset_id:
            if full:
                try:
                    return _get(self.previews, memory_key)
                except KeyError:
                    pass
            try:
                return self._cached(conn, asset_id, identity, sessions, full=full)
            except KeyError:
                pass
            # The dedicated autocommit connection releases this lock on every exit.
            if not conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked',
                                (f'wvb-{"photo-preview" if full else "thumbnail"}:{asset_id}',)).fetchone()['locked']:
                raise AccountBusy
            try:
                return self._cached(conn, asset_id, identity, sessions, full=full)
            except KeyError:
                pass
        else:
            key = owner, app.revision, identity, sessions
            try:
                return _get(self.cache, key)
            except KeyError:
                pass
        if self.slots.locked():
            raise AccountBusy
        async with self.slots, asyncio.timeout(15 if full else 10):
            task = asyncio.create_task(self._load(sessions, document, full=full))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=.25)
                    if await request.is_disconnected():
                        return None
                data, session, doc = task.result()
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if asset_id and data and not await asyncio.to_thread(
                    _decodes, data, MAX_FULL_EDGE if full else MAX_EDGE, 6 if full else 3):
                raise OSError('Invalid thumbnail')
        latest = await asyncio.to_thread(telegram_application.load, self.db)
        if self.refresh_sources is not None:
            self.registry.refresh(await asyncio.to_thread(self.refresh_sources))
        if (not latest.enabled or latest.revision != app.revision or latest.relay != app.relay
                or latest.relay_account != app.relay_account or not self.auth.session_active(owner)
                or resolve(conn)[:2] != (identity, sessions)):
            raise LookupError
        if not asset_id:
            _put(self.cache, key, data, 180 if data else 45, 128)
        elif full:
            if data:
                self._save(conn, asset_id, identity, session, doc, data, full=True)
            _put(self.previews, memory_key, data, 180 if data else 45, 64)
        elif data:
            self._save(conn, asset_id, identity, session, doc, data)
        return data
