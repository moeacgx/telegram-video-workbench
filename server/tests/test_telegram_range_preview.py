import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from telethon import errors, types, utils

from app import main
from app.asset_fields import MemoryFieldStore
from app.assets_api import memory_stores
from app.config import Settings
from app.intake import Media, MemoryIntakeStore, NewAsset, RelayEvent, SourceRef, forward_key
from app.telegram.runtime import AccountBusy


RELAY = 22
PEER = utils.get_peer_id(types.PeerChannel(RELAY))
DATA = bytes(range(251)) * 1307
TOKEN = 'operator-range-fixture'
AUTH = {'Authorization': f'Bearer {TOKEN}'}


class Telegram:
    def __init__(self):
        self.document = SimpleNamespace(id=12, size=len(DATA), mime_type='video/mp4')
        self.message = SimpleNamespace(id=81, chat_id=PEER, video=True, document=self.document)
        self.calls = []
        self.opened = self.closed = self.readers_closed = 0
        self.on_open = lambda: None
        self.blocked = None
        self.read_count = 0
        self.fail_read = None

    @asynccontextmanager
    async def open_user(self, db, account):
        assert account == 'user:7'
        self.opened += 1
        try:
            self.on_open()
            yield self
        finally:
            await asyncio.sleep(0)
            self.closed += 1

    async def get_entity(self, peer):
        assert peer == PEER
        return SimpleNamespace()

    async def get_messages(self, peer, *, ids):
        assert ids == 81
        return self.message

    def iter_download(self, document, *, offset, chunk_size, request_size, limit=None):
        assert document is self.document
        assert 0 < chunk_size == request_size <= 256 * 1024
        assert offset % chunk_size == 0
        self.calls.append((offset, chunk_size, limit))
        stop = len(DATA) if limit is None else offset + chunk_size * limit

        async def chunks():
            for position in range(offset, stop, chunk_size):
                self.read_count += 1
                if self.read_count == self.fail_read:
                    raise errors.ChannelPrivateError(request=None)
                if self.blocked is not None:
                    self.blocked.set()
                    await asyncio.Future()
                yield memoryview(DATA)[position:position + chunk_size]

        reader = chunks()

        telegram = self

        class Download:
            def __aiter__(self):
                return reader

            async def close(self):
                await reader.aclose()
                await asyncio.sleep(0)
                telegram.readers_closed += 1

        return Download()


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    telegram = Telegram()
    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_ACCOUNT_ID', '7')
    monkeypatch.setenv('WVB_TELEGRAM_RELAY', str(PEER))
    monkeypatch.setenv('WVB_SOURCES', json.dumps([
        {'id': 'other', 'kind': 'channel', 'name': '其他来源', 'peer': 23, 'account': 'user:8'},
    ]))
    monkeypatch.delenv('WVB_SOURCES_FILE', raising=False)
    monkeypatch.setattr(main, 'authorized_user', telegram.open_user)
    monkeypatch.setattr(main, 'connect', Mock(side_effect=AssertionError('此用例不应连接数据库')))
    intake = MemoryIntakeStore()
    asset = intake.observe_relay(RelayEvent(RELAY, 81, Media('video', size_bytes=len(DATA)))).asset
    settings = Settings('offline-unused', tmp_path / 'attachments', operator_token=TOKEN, media_cache_dir=tmp_path)
    app = main.create_app(settings, stores=memory_stores(intake, MemoryFieldStore()))
    return telegram, intake, asset, app, tmp_path


def url(asset):
    return f'/api/assets/{asset.id}/preview'


def test_remote_middle_tail_head_and_unsatisfiable_range(workbench):
    tg, _, asset, app, _ = workbench
    with TestClient(app) as http:
        assert http.get(url(asset), headers={'Range': 'bytes=1-2'}).status_code == 401
        assert tg.opened == 0

        head = http.head(url(asset), headers=AUTH)
        assert head.status_code == 200
        assert head.headers['content-length'] == str(len(DATA)) and head.headers['content-type'] == 'video/mp4'
        assert head.content == b'' and tg.opened == tg.closed == 1 and tg.calls == []

        invalid = http.get(url(asset), headers={**AUTH, 'Range': f'bytes={len(DATA)}-'})
        assert invalid.status_code == 416 and invalid.headers['content-range'] == f'bytes */{len(DATA)}'
        assert tg.opened == tg.closed == 2 and tg.calls == []

        start, stop = 269999, 270014
        middle = http.get(url(asset), params={'chatId': -999, 'messageId': 55},
                          headers={**AUTH, 'Range': f'bytes={start}-{stop - 1}'})
        assert middle.status_code == 206 and middle.content == DATA[start:stop]
        assert middle.headers['content-range'] == f'bytes {start}-{stop - 1}/{len(DATA)}'
        assert middle.headers['content-length'] == str(stop - start)
        offset, block, count = tg.calls[0]
        assert 0 < offset <= start < offset + block and count == 1 and tg.read_count == 1

        tail = http.get(url(asset), headers={**AUTH, 'Range': f'bytes={len(DATA) - 4}-{len(DATA) + 99}'})
        assert tail.status_code == 206 and tail.content == DATA[-4:]
        assert tg.opened == tg.closed == 6 and tg.readers_closed == 2


def test_completed_cache_takes_over_on_next_request(workbench):
    tg, _, asset, app, cache = workbench
    with TestClient(app) as http:
        headers = {**AUTH, 'Range': 'bytes=2-5'}
        assert http.get(url(asset), headers=headers).content == DATA[2:6]
        (cache / f'{asset.id}.mp4').write_bytes(DATA)
        tg.on_open = lambda: pytest.fail('已缓存原片不应访问 Telegram')
        response = http.get(url(asset), headers=headers)
        assert response.status_code == 206 and response.content == DATA[2:6]
        assert len(tg.calls) == 1


def test_account_lock_retries_then_completed_cache_wins(workbench):
    tg, _, asset, app, cache = workbench

    def locked():
        raise AccountBusy('已授权账号正在准备原片。')

    tg.on_open = locked
    with TestClient(app) as http:
        headers = {**AUTH, 'Range': 'bytes=2-5'}
        busy = http.get(url(asset), headers=headers)
        assert busy.status_code == 503 and busy.headers['retry-after'] == '1'
        assert 'x-wvb-preview-state' not in busy.headers
        assert tg.opened == tg.closed == 1 and tg.calls == []

        (cache / f'{asset.id}.mp4').write_bytes(DATA)
        response = http.get(url(asset), headers=headers)
        assert response.status_code == 206 and response.content == DATA[2:6]
        assert tg.opened == 1


def test_range_crossing_blocks_only_fetches_required_blocks(workbench):
    tg, _, asset, app, _ = workbench
    start, stop = 65533, 131080
    with TestClient(app) as http:
        response = http.get(url(asset), headers={**AUTH, 'Range': f'bytes={start}-{stop - 1}'})
    assert response.status_code == 206 and response.content == DATA[start:stop]
    assert tg.calls == [(0, 65536, 3)] and tg.read_count == 3 and tg.readers_closed == 1


def test_bound_source_and_relay_are_required(workbench):
    tg, intake, _, app, _ = workbench
    ref = SourceRef(24, 6)
    source = intake.register(NewAsset('source', Media('video'), ref=ref), 'forward', forward_key(ref))
    intake.settle(source.receipt.id, 'sent', relay=(RELAY, 82))
    other = intake.observe_relay(RelayEvent(RELAY + 1, 81, Media('video'))).asset
    with TestClient(app) as http:
        denied = http.get(url(source.asset), headers=AUTH)
        missing = http.get(url(other), headers=AUTH)
    assert denied.status_code == 403 and 'content-range' not in denied.headers
    assert missing.status_code == 409 and 'x-wvb-preview-state' not in missing.headers
    assert tg.opened == 0


def test_verified_cache_receipt_pins_the_relay_message(workbench, monkeypatch):
    tg, intake, asset, _, cache = workbench

    class IntakeWithJob:
        conn = object()
        asset = staticmethod(intake.asset)
        receipts = staticmethod(intake.receipts)

    job = Mock()
    job.get.return_value = {'verified': {'relay': PEER, 'message_id': 82, 'size': len(DATA)}}
    monkeypatch.setattr(main, 'PgIntakeStore', IntakeWithJob)
    monkeypatch.setattr(main, 'PgOriginalJobs', Mock(return_value=job))
    settings = Settings('offline-unused', cache / 'attachments', operator_token=TOKEN, media_cache_dir=cache)
    app = main.create_app(settings, stores=memory_stores(IntakeWithJob(), MemoryFieldStore()))

    with TestClient(app) as http:
        response = http.get(url(asset), headers=AUTH)
    assert response.status_code == 409
    job.get.assert_called_once_with(asset.id)
    assert tg.opened == 0


@pytest.mark.parametrize('revocation', ['protected-message', 'private-channel', 'changed-document'])
def test_source_change_between_metadata_and_reader_prevents_stream(workbench, revocation):
    tg, _, asset, app, _ = workbench

    async def get_messages(peer, *, ids):
        if tg.opened == 2:
            if revocation == 'protected-message':
                tg.message.noforwards = True
            elif revocation == 'private-channel':
                raise errors.ChannelPrivateError(request=None)
            else:
                tg.document.id += 1
        return tg.message

    tg.get_messages = get_messages
    with TestClient(app) as http:
        response = http.get(url(asset), headers={**AUTH, 'Range': 'bytes=2-5'})
    assert response.status_code == (409 if revocation == 'changed-document' else 403)
    assert 'content-range' not in response.headers and response.headers['cache-control'] == 'private, no-store'
    assert tg.opened == tg.closed == 2 and tg.calls == []


@pytest.mark.parametrize('stage', ['metadata', 'reader-entry', 'read', 'send'])
@pytest.mark.parametrize('cancel_request', [False, True])
@pytest.mark.asyncio
async def test_interrupted_request_releases_session_and_reader(workbench, stage, cancel_request):
    tg, _, asset, app, _ = workbench
    blocked = asyncio.Event()
    messages = []

    async def get_messages(peer, *, ids):
        if (stage == 'metadata' and tg.opened == 1) or (stage == 'reader-entry' and tg.opened == 2):
            blocked.set()
            await asyncio.Future()
        return tg.message

    tg.get_messages = get_messages
    if stage == 'read':
        tg.blocked = blocked

    async def receive():
        if cancel_request:
            await asyncio.Future()
        await blocked.wait()
        return {'type': 'http.disconnect'}

    async def send(message):
        messages.append(message)
        if stage == 'send' and message['type'] == 'http.response.body':
            blocked.set()
            await asyncio.Future()

    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
        'scheme': 'http', 'http_version': '1.1', 'method': 'GET', 'path': url(asset), 'query_string': b'',
        'headers': [(b'authorization', f'Bearer {TOKEN}'.encode()), (b'range', b'bytes=2-99999')],
    }
    task = asyncio.create_task(app(scope, receive, send))
    if cancel_request:
        try:
            await asyncio.wait_for(blocked.wait(), timeout=2)
        finally:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    else:
        await asyncio.wait_for(task, timeout=2)
    assert tg.opened == tg.closed == (1 if stage == 'metadata' else 2)
    assert tg.readers_closed == int(stage in ('read', 'send'))
    assert [message['type'] for message in messages] == (
        ['http.response.start', 'http.response.body'] if stage == 'send' else [])


def test_incompatible_container_has_no_download(workbench):
    tg, _, asset, app, _ = workbench
    tg.document.mime_type = 'video/x-matroska'
    with TestClient(app) as http:
        response = http.get(url(asset), headers={**AUTH, 'Range': 'bytes=1-2'})
    assert response.status_code == 415 and response.headers['cache-control'] == 'private, no-store'
    assert tg.opened == tg.closed == 1 and tg.calls == []


def test_read_permission_lost_midstream_aborts_body(workbench):
    tg, _, asset, app, _ = workbench
    tg.fail_read = 2
    with TestClient(app) as http, pytest.raises(OSError, match='became unavailable'):
        http.get(url(asset), headers={**AUTH, 'Range': 'bytes=2-99999'})
    assert tg.opened == tg.closed == 2 and tg.read_count == 2 and tg.readers_closed == 1
