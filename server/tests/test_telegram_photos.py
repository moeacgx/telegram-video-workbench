"""Telegram 图片原图选择、完整下载与附件登记。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telethon import types

from app.attachments import AttachmentError, AttachmentStore
from app.telegram import photos


def photo_size(kind, width, height, size=None):
    if kind == 'static':
        return types.PhotoSize(type='x', w=width, h=height, size=size)
    return types.PhotoSizeProgressive(type='y', w=width, h=height, sizes=size or [1])


def fake_photo(sizes):
    return types.Photo(id=77, access_hash=123, file_reference=b'ref', date=None, sizes=sizes, dc_id=2,
                       has_stickers=False)


def test_largest_photo_size_prefers_largest_area_including_progressive_and_skips_thumbnails():
    photo = fake_photo([
        types.PhotoStrippedSize(type='i', bytes=b'\x01\x02'),
        types.PhotoCachedSize(type='s', w=10, h=10, bytes=b'x'),
        photo_size('static', 100, 80, size=1000),
        photo_size('progressive', 320, 240, size=[500, 2500]),
        photo_size('static', 300, 300, size=5000),
    ])
    choice = photos.largest_photo_size(photo)
    assert (choice.width, choice.height, choice.length) == (300, 300, 5000)
    assert choice.kind == 'static'


def test_largest_photo_size_rejects_missing_or_oversized_full_static():
    with pytest.raises(photos.PhotoRejected):
        photos.largest_photo_size(fake_photo([types.PhotoStrippedSize(type='i', bytes=b'\x01')]))
    with pytest.raises(photos.PhotoRejected, match='上限'):
        photos.largest_photo_size(fake_photo([photo_size('static', 1000, 1000, size=photos.MAX_PHOTO_BYTES + 1)]))


class Stream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    def __aiter__(self):
        async def rows():
            for chunk in self.chunks:
                yield chunk
        return rows()

    async def close(self):
        self.closed = True


class FakeTelegram:
    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = []
        self.stream = Stream(chunks)

    def iter_download(self, location, **options):
        self.calls.append((location, options))
        return self.stream


def test_download_photo_downloads_selected_full_size_completely():
    photo = fake_photo([photo_size('progressive', 800, 600, size=[1000, 3000])])
    choice = photos.largest_photo_size(photo)
    tg = FakeTelegram([b'ab', b'c'])
    # length 3: simulate a complete 3-byte image stream.
    choice = choice.__class__(choice.kind, choice.size_type, 3, choice.width, choice.height)
    assert asyncio.run(photos.download_photo(tg, photo, choice)) == b'abc'
    location, options = tg.calls[0]
    assert isinstance(location, types.InputPhotoFileLocation)
    assert (location.id, location.access_hash, location.thumb_size) == (77, 123, 'y')
    assert options['dc_id'] == 2 and options['limit'] == 1 and options['file_size'] == 3
    assert tg.stream.closed


def test_download_photo_rejects_incomplete_stream():
    photo = fake_photo([photo_size('static', 800, 600, size=5)])
    choice = photos.largest_photo_size(photo)
    with pytest.raises(photos.PhotoRejected, match='不完整'):
        asyncio.run(photos.download_photo(FakeTelegram([b'abc']), photo, choice))


def test_decode_check_accepts_real_jpeg_and_rejects_garbage(tmp_path):
    from pathlib import Path
    candidates = list(Path(__file__).resolve().parents[2].glob('src/media/*.jpg'))
    if not candidates:
        pytest.skip('no bundled JPEG sample')
    data = candidates[0].read_bytes()
    assert photos.decodable_image(data, 'image/jpeg')
    assert not photos.decodable_image(b'\xff\xd8\xffgarbage', 'image/jpeg')


class Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConn:
    def __init__(self, existing=False, origin_row=None):
        self.existing = existing
        self.photo_origin = None
        self.origin_row = origin_row
        self.origin_sql = None

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params):
        if 'INSERT INTO attachments' in sql:
            if self.existing:
                return Result({'id': params[0], 'sha256': params[1], 'size_bytes': params[2],
                               'media_type': params[3], 'storage_key': params[4]})
            return Result({'id': uuid4(), 'sha256': params[1], 'size_bytes': params[2],
                           'media_type': params[3], 'storage_key': params[4]})
        if 'INSERT INTO photo_origins' in sql:
            self.photo_origin = params
            self.origin_sql = sql
            if self.origin_row is None:
                self.origin_row = {'original_sha256': params[3], 'original_size': params[4],
                                   'source_photo_id': params[5]}
            return Result()
        if 'SELECT original_sha256, original_size, source_photo_id FROM photo_origins' in sql:
            return Result(self.origin_row)
        raise AssertionError(sql)


class FakeDb:
    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def __call__(self):
        yield self.conn


def jpeg_bytes(size=64):
    return b'\xff\xd8\xff' + b'\x00' * size


def test_store_photo_attachment_allows_internal_16mb_limit_and_records_origin(tmp_path):
    files = AttachmentStore(tmp_path / 'attachments', 2 * 1024 * 1024)
    data = jpeg_bytes(3 * 1024 * 1024)
    with pytest.raises(AttachmentError):
        files.check(data, 'image/jpeg', None)  # 外部手传仍限制 2 MiB
    conn = FakeConn()
    stored = photos.store_photo_attachment(FakeDb(conn), files, uuid4(), data, source_photo_id=77,
                                           decode=lambda raw, mime: True)
    assert stored['sha256'] == sha256(data).hexdigest()
    assert stored['size'] == len(data) and stored['mediaType'] == 'image/jpeg'
    assert stored['url'].startswith('/api/attachments/')
    origin = conn.photo_origin
    assert origin[3] == stored['sha256'] and origin[4] == len(data) and origin[5] == 77
    assert 'ON CONFLICT (asset_id, attachment_id) DO NOTHING' in conn.origin_sql
    assert 'DO UPDATE' not in conn.origin_sql
    # 相同内容写入不同附件记录是幂等的，文件不会被覆盖。
    again = photos.store_photo_attachment(FakeDb(FakeConn(existing=True)), files, uuid4(), data,
                                          decode=lambda raw, mime: True)
    assert again['sha256'] == stored['sha256']


def test_store_photo_attachment_rejects_conflicting_existing_origin(tmp_path):
    files = AttachmentStore(tmp_path / 'attachments', 2 * 1024 * 1024)
    data = jpeg_bytes()
    conn = FakeConn(origin_row={'original_sha256': '0' * 64, 'original_size': len(data), 'source_photo_id': 1})
    with pytest.raises(photos.PhotoRejected, match='不一致'):
        photos.store_photo_attachment(FakeDb(conn), files, uuid4(), data, decode=lambda raw, mime: True)


def test_store_photo_attachment_rejects_undecodable_or_unknown_format(tmp_path):
    files = AttachmentStore(tmp_path / 'attachments', 2 * 1024 * 1024)
    with pytest.raises(photos.PhotoRejected, match='只接受'):
        photos.store_photo_attachment(FakeDb(FakeConn()), files, uuid4(), b'not-an-image')
    with pytest.raises(photos.PhotoRejected, match='无法解码'):
        photos.store_photo_attachment(FakeDb(FakeConn()), files, uuid4(), jpeg_bytes(), decode=lambda *_: False)


class UserSession:
    def __init__(self):
        self.entered = False

    @asynccontextmanager
    async def open(self, db, account):
        self.entered = True
        yield SimpleNamespace(account=account)


def test_fetch_photo_original_verifies_target_downloads_once_and_stores(monkeypatch):
    from app.telegram_application import Application

    asset_id = uuid4()
    target = SimpleNamespace(asset=SimpleNamespace(media=SimpleNamespace(kind='photo')), source=None,
                             source_account=None, message_id=9, copy_document_id=None)
    attachment_id = uuid4()
    calls = {}

    class Conn(FakeConn):
        def execute(self, sql, params):
            if 'FROM account_sessions' in sql:
                return Result({'updated_at': None} if params[0] == 'user:1' else None)
            return super().execute(sql, params)

    db = FakeDb(Conn())
    monkeypatch.setattr(photos, 'PgIntakeStore', lambda conn: conn)
    monkeypatch.setattr(photos, 'photo_target', lambda store, registry, relay, aid: target)
    photo = fake_photo([photo_size('static', 800, 600, size=3)])
    monkeypatch.setattr(photos, 'relay_document', lambda tg, relay, target: asyncio.sleep(0, result=photo))
    monkeypatch.setattr(photos, 'download_photo', lambda tg, doc, size: asyncio.sleep(0, result=b'abc'))
    monkeypatch.setattr(photos, 'store_photo_attachment', lambda *a, **k: calls.update(download=photo) or
                        {'id': str(attachment_id), 'url': '/api/attachments/x.jpg'})
    token = photos.telegram_application.current.set(
        Application(enabled=True, relay=str(-1001234567890), relay_account='user:1'))
    try:
        result = asyncio.run(photos.fetch_photo_original(db, None, asset_id, AttachmentStore('/tmp', 1),
                                                         open_user=UserSession().open))
        assert result['id'] == str(attachment_id)
        assert calls['download'] is photo
    finally:
        photos.telegram_application.current.reset(token)


def test_fetch_photo_original_refuses_when_telegram_or_permission_missing():
    from app.telegram_application import Application

    db = FakeDb(FakeConn())
    token = photos.telegram_application.current.set(Application(enabled=False, relay=''))
    try:
        with pytest.raises(photos.PhotoUnavailable, match='启用 Telegram'):
            asyncio.run(photos.fetch_photo_original(db, None, uuid4(), AttachmentStore('/tmp', 1)))
    finally:
        photos.telegram_application.current.reset(token)


def test_fetch_photo_original_preserves_account_busy(monkeypatch):
    from app.telegram.runtime import AccountBusy
    from app.telegram_application import Application

    asset_id = uuid4()
    target = SimpleNamespace(asset=SimpleNamespace(media=SimpleNamespace(kind='photo')), source=None,
                             source_account=None, message_id=9, copy_document_id=None)

    class Conn(FakeConn):
        def execute(self, sql, params):
            if 'FROM account_sessions' in sql:
                return Result({'updated_at': None} if params[0] == 'user:1' else None)
            return super().execute(sql, params)

    class BusySession:
        @asynccontextmanager
        async def open(self, db, account):
            raise AccountBusy('Telegram 账号正在执行其他操作')
            yield

    monkeypatch.setattr(photos, 'PgIntakeStore', lambda conn: conn)
    monkeypatch.setattr(photos, 'photo_target', lambda store, registry, relay, aid: target)
    token = photos.telegram_application.current.set(
        Application(enabled=True, relay=str(-1001234567890), relay_account='user:1'))
    try:
        with pytest.raises(AccountBusy):
            asyncio.run(photos.fetch_photo_original(FakeDb(Conn()), None, asset_id,
                                                    AttachmentStore('/tmp', 1), open_user=BusySession().open))
    finally:
        photos.telegram_application.current.reset(token)
