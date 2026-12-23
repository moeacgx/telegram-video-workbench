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
from app.telegram.thumbnails import Thumbnails, _asset_media, _key, _media_size, _thumbnail
from app.topics import Source, SourceRegistry

RELAY = 22
PEER = utils.get_peer_id(types.PeerChannel(RELAY))
JPEG = b'\xff\xd8\xff\xc0\x00\x08\x08\x00\x20\x00\x20\x01\xff\xd9'


def photo():
    return types.Photo(
        id=123456789, access_hash=987654321, file_reference=b'reference', date=None,
        sizes=[types.PhotoSize(type='m', w=320, h=320, size=len(JPEG))], dc_id=2)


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


class PhotoTelegram:
    def __init__(self):
        self.locations = []
        self.streams = []

    def iter_download(self, location, *, dc_id, request_size, limit):
        self.locations.append((location, dc_id, request_size, limit))
        stream = Stream(JPEG)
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
