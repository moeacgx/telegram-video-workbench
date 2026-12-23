from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from telethon import types, utils

from app.intake import Album, Media, MemoryIntakeStore, NewAsset, SourceRef, forward_key
from app.telegram.originals import (
    CacheConflict, CacheRejected, OriginalTarget, original_target, preview_document,
    preview_target, relay_document,
)
from app.telegram.runtime import SourceDenied
from app.telegram.thumbnails import (
    FULL_CHUNK, MAX_FULL_BYTES, Thumbnails, _asset_media, _jpeg, _key, _media_size, _thumbnail,
)
from app.topics import Source, SourceRegistry

RELAY = 22
PEER = utils.get_peer_id(types.PeerChannel(RELAY))
JPEG = b'\xff\xd8\xff\xc0\x00\x08\x08\x00\x20\x00\x20\x01\xff\xd9'


def photo():
    return types.Photo(
        id=123456789, access_hash=987654321, file_reference=b'reference', date=None,
        sizes=[types.PhotoSize(type='m', w=320, h=320, size=len(JPEG))], dc_id=2)


def jpeg_with_padding(padding=0):
    return JPEG[:-2] + (b'\x00' * padding) + JPEG[-2:]


def sized_photo(sizes):
    return types.Photo(
        id=123456789, access_hash=987654321, file_reference=b'reference', date=None,
        sizes=sizes, dc_id=2)


def message_for(media, *, message_id=6, chat_id=None, grouped_id=None, file_size=None):
    return SimpleNamespace(
        id=message_id, chat_id=chat_id, document=None, photo=media, video=False,
        grouped_id=grouped_id, fwd_from=None, reply_to=None, edit_date=None,
        noforwards=False, ttl_period=None,
        file=SimpleNamespace(size=len(JPEG) if file_size is None else file_size),
        media=types.MessageMediaPhoto(photo=media))


class Stream:
    def __init__(self, data):
        self.data = data
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.data is None:
            raise StopAsyncIteration
        data, self.data = self.data, None
        return data

    async def close(self):
        self.closed = True


class ChunkStream:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.chunks:
            raise StopAsyncIteration
        return self.chunks.pop(0)

    async def close(self):
        self.closed = True


class PhotoTelegram:
    def __init__(self):
        self.locations = []
        self.streams = []

    def iter_download(self, location, *, dc_id, request_size, limit):
        self.locations.append((location, dc_id, request_size, limit))
        stream = Stream(JPEG)
        self.streams.append(stream)
        return stream


class SizedPhotoTelegram:
    def __init__(self, files):
        self.files = files
        self.calls = []
        self.streams = []

    def iter_download(self, location, *, dc_id, request_size, limit=None, file_size=None):
        self.calls.append((location, dc_id, request_size, limit, file_size))
        data = self.files[location.thumb_size]
        chunks = [data[i:i + request_size] for i in range(0, len(data), request_size)]
        if limit is not None:
            chunks = chunks[:limit]
        stream = ChunkStream(chunks)
        self.streams.append(stream)
        return stream


def photo_asset(*, sent=True, album=None):
    store = MemoryIntakeStore()
    ref = SourceRef(24, 6)
    item = store.register(NewAsset('source', Media('photo', size_bytes=len(JPEG)), ref=ref, album=album),
                          'forward', forward_key(ref))
    if sent:
        store.settle(item.receipt.id, 'sent', relay=(RELAY, 81))
    source = Source('source', 'channel', '来源', 24, 'user:8')
    return store, SourceRegistry([source]), item.asset, source


@pytest.mark.asyncio
async def test_photo_thumbnail_downloads_photo_size_with_input_photo_location():
    p = photo()
    tg = PhotoTelegram()
    assert await _thumbnail(tg, p) == JPEG
    location, dc_id, request_size, limit = tg.locations[0]
    assert isinstance(location, types.InputPhotoFileLocation)
    assert (location.id, location.access_hash, location.file_reference, location.thumb_size) == (
        p.id, p.access_hash, p.file_reference, 'm')
    assert dc_id == p.dc_id and request_size == 128 * 1024 and limit == 1
    assert tg.streams[0].closed


@pytest.mark.asyncio
async def test_grid_photo_thumbnail_stays_small_while_full_variant_picks_clear_size():
    p = sized_photo([
        types.PhotoSize(type='s', w=90, h=90, size=len(JPEG)),
        types.PhotoSize(type='m', w=320, h=320, size=len(JPEG)),
        types.PhotoSize(type='x', w=800, h=800, size=len(JPEG)),
        types.PhotoSize(type='y', w=1280, h=1280, size=len(JPEG)),
        types.PhotoSize(type='w', w=2560, h=2560, size=len(JPEG)),
        types.PhotoStrippedSize(type='i', bytes=bytes([1, 2, 3, 4])),
    ])
    files = {size.type: JPEG for size in p.sizes if hasattr(size, 'type')}
    grid_tg = SizedPhotoTelegram(files)
    assert await _thumbnail(grid_tg, p) == JPEG
    grid_location, _, grid_request, grid_limit, grid_file_size = grid_tg.calls[0]
    assert isinstance(grid_location, types.InputPhotoFileLocation)
    assert grid_location.thumb_size == 'm'
    assert grid_request == 128 * 1024 and grid_limit == 1 and grid_file_size is None

    full_tg = SizedPhotoTelegram(files)
    assert await _thumbnail(full_tg, p, full=True) == JPEG
    full_location, _, full_request, full_limit, full_file_size = full_tg.calls[0]
    assert full_location.thumb_size == 'w'
    assert full_request == FULL_CHUNK and full_file_size == len(JPEG) and full_limit >= 1
    assert all(stream.closed for stream in full_tg.streams)


@pytest.mark.asyncio
async def test_full_photo_thumbnail_streams_large_jpeg_beyond_grid_limits():
    big = jpeg_with_padding(600 * 1024)
    assert len(big) > 128 * 1024 and len(big) <= MAX_FULL_BYTES
    assert _jpeg(big) is None
    assert _jpeg(big, max_edge=2560, max_bytes=MAX_FULL_BYTES) == big
    p = sized_photo([
        types.PhotoSize(type='m', w=320, h=320, size=len(JPEG)),
        types.PhotoSize(type='y', w=1280, h=960, size=len(big)),
    ])
    tg = SizedPhotoTelegram({'m': JPEG, 'y': big})
    assert await _thumbnail(tg, p) == JPEG
    assert tg.calls[0][0].thumb_size == 'm'
    assert await _thumbnail(tg, p, full=True) == big
    location, _, request, limit, file_size = tg.calls[-1]
    assert location.thumb_size == 'y' and request == FULL_CHUNK
    assert file_size == len(big) and limit == (len(big) + FULL_CHUNK - 1) // FULL_CHUNK + 1


def test_photo_media_size_is_positive_for_thumbnail_cache():
    assert _media_size(photo()) == len(JPEG)


def test_photo_preview_target_is_allowed_but_original_target_stays_video_only():
    store, registry, asset, _ = photo_asset()
    target = preview_target(store, registry, RELAY, asset.id)
    assert target.message_id == 81 and target.source is None
    with pytest.raises(CacheRejected):
        original_target(store, registry, RELAY, asset.id)


def test_asset_media_accepts_photo_and_keeps_video_verification():
    p = photo()
    asset = SimpleNamespace(media=Media('photo', size_bytes=len(JPEG)))
    assert _asset_media(p, asset, {}) is p
    with pytest.raises(SourceDenied):
        _asset_media(SimpleNamespace(id=p.id), asset, {})
    video = SimpleNamespace(media=Media('video', size_bytes=10))
    document = SimpleNamespace(id=7, size=10)
    assert _asset_media(document, video, {'document_id': 7, 'size': 10}) is document
    with pytest.raises(SourceDenied):
        _asset_media(document, video, {'document_id': 7, 'size': 11})


@pytest.mark.asyncio
async def test_relay_photo_thumbnail_reads_the_photo_message_for_its_receipt():
    store, registry, asset, _ = photo_asset()
    target = preview_target(store, registry, RELAY, asset.id)
    p = photo()
    tg = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace()),
                         get_messages=AsyncMock(return_value=message_for(p, message_id=81, chat_id=PEER)))
    assert await preview_document(tg, PEER, target) is p
    assert await relay_document(tg, PEER, target) is p


@pytest.mark.asyncio
async def test_source_photo_album_member_is_verified_before_thumbnail():
    album = Album(group_id=555, index=2, size=3)
    _, _, asset, source = photo_asset(sent=False, album=album)
    asset = SimpleNamespace(id=asset.id, ref=asset.ref, media=asset.media, album=asset.album)
    target = OriginalTarget(asset, 6, source.account, source, datetime(2026, 12, 1, tzinfo=UTC))
    p = photo()
    channel = types.Channel(id=24, title='来源', photo=types.ChatPhotoEmpty(), date=None, broadcast=True)
    message = message_for(p, message_id=6, chat_id=utils.get_peer_id(types.PeerChannel(24)), grouped_id=555)
    tg = SimpleNamespace(get_entity=AsyncMock(return_value=channel), get_messages=AsyncMock(return_value=message))
    assert await preview_document(tg, PEER, target) is p
    message.grouped_id = 556
    with pytest.raises(CacheConflict):
        await preview_document(tg, PEER, target)


def test_history_issuer_creates_ticket_for_photo_album_member():
    class Auth:
        def session_owner(self, request):
            return b'owner'

    thumbnails = Thumbnails(None, SourceRegistry([]), Auth())
    p = photo()
    message = message_for(p, chat_id=utils.get_peer_id(types.PeerChannel(24)), grouped_id=555)
    key = thumbnails.history_issuer(None, Source('s', 'channel', '来源', 24, 'user:8'))(message)
    assert key
    ticket = thumbnails.tickets[key][1]
    assert ticket.document == p.id and ticket.message == 6


def test_cached_asset_thumbnail_returns_persisted_jpeg_for_the_same_session():
    class Connection:
        def __init__(self, row):
            self.row = row

        def execute(self, sql, params):
            return SimpleNamespace(fetchone=lambda: self.row)

    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    row = {
        'document_id': 7, 'document_size': 10,
        'session_key': _key('user:7', stamp.timestamp()),
        'digest': sha256(JPEG).hexdigest(), 'jpeg': JPEG,
    }
    identity = ('a' * 64, 3, 81, None, None, None, 7, 10)
    assert Thumbnails._cached(Connection(row), uuid4(), identity, (('user:7', stamp),)) == JPEG
    with pytest.raises(KeyError):
        Thumbnails._cached(Connection(row), uuid4(), identity,
                           (('user:7', datetime(2026, 12, 2, tzinfo=UTC)),))


def test_cached_photo_preview_uses_its_own_table_and_larger_jpeg_limit():
    class Connection:
        def __init__(self, row):
            self.row, self.sql = row, ''

        def execute(self, sql, params):
            self.sql = sql
            return SimpleNamespace(fetchone=lambda: self.row)

    big = jpeg_with_padding(300 * 1024)
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    row = {
        'document_id': 7, 'document_size': 10,
        'session_key': _key('user:7', stamp.timestamp()),
        'digest': sha256(big).hexdigest(), 'jpeg': big,
    }
    identity = ('a' * 64, 3, 81, None, None, None, 7, 10)
    conn = Connection(row)
    assert Thumbnails._cached(conn, uuid4(), identity, (('user:7', stamp),), full=True) == big
    assert 'asset_photo_previews' in conn.sql
    with pytest.raises(KeyError):
        Thumbnails._cached(conn, uuid4(), identity, (('user:7', stamp),))


@pytest.mark.asyncio
async def test_full_variant_rejects_video_asset_through_asset_endpoint(monkeypatch):
    from contextlib import nullcontext
    from app.telegram import thumbnails as thumbnails_module

    class Auth:
        def session_owner(self, request):
            return b'owner'

    class Connection:
        def execute(self, *args, **kwargs):
            raise AssertionError('视频大图请求不应继续读取数据库')

    class Db:
        def __call__(self):
            return nullcontext(Connection())

    app = SimpleNamespace(enabled=True, relay=str(RELAY), revision=1, relay_account='')
    video = SimpleNamespace(media=SimpleNamespace(kind='video'), album=None, ref=None)
    target = SimpleNamespace(asset=video, message_id=81, source=None, source_account='')
    monkeypatch.setattr(thumbnails_module.telegram_application, 'get', lambda: app)
    monkeypatch.setattr(thumbnails_module, 'PgOriginalJobs', lambda conn: SimpleNamespace(get=lambda asset_id: None))
    monkeypatch.setattr(thumbnails_module, 'PgIntakeStore', lambda conn: SimpleNamespace())
    monkeypatch.setattr(thumbnails_module, 'preview_target', lambda *args, **kwargs: target)
    thumbnails = Thumbnails(Db(), SourceRegistry([]), Auth())
    response = await thumbnails.asset(SimpleNamespace(), uuid4(), variant='full')
    assert response.status_code == 404
