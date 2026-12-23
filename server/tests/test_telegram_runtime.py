from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.intake import IntakeService, Media, MemoryIntakeStore, NewAsset, SourceMessage, SourceRef, forward_key, policy_for
from app.telegram.transports import TelethonSourceTransport
from app.telegram.worker_api import worker_router
from app.telegram_login_api import login_router
from app.topics import Source, SourceRegistry


def test_login_disabled_never_creates_client(monkeypatch):
    monkeypatch.delenv('WVB_TELEGRAM_ENABLED', raising=False)
    app = FastAPI()
    factory = AsyncMock()
    app.include_router(login_router(None, factory))
    response = TestClient(app).post('/api/telegram/login/send', json={'phone': '+10000000000'})
    assert response.status_code == 503
    factory.assert_not_called()


@pytest.mark.parametrize('two_factor', [False, True])
def test_login_verifies_code_and_stores_only_the_final_session(monkeypatch, two_factor):
    import app.telegram_login_api as login_api

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'operator-fixture')
    monkeypatch.setattr(login_api, 'SessionCipher', SimpleNamespace(from_env=lambda: 'cipher'))
    stored = []
    monkeypatch.setattr(login_api, 'save_session', lambda *args: stored.append(args))
    password_needed = type('SessionPasswordNeededError', (Exception,), {})
    clients = []

    def factory(state):
        attempt = len(clients)
        tg = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(),
                             session=SimpleNamespace(save=lambda: f'session-{attempt}'),
                             send_code_request=AsyncMock(return_value=SimpleNamespace(phone_code_hash='hash')),
                             sign_in=AsyncMock(return_value=SimpleNamespace(id=7)))
        if two_factor and attempt == 1:
            tg.sign_in.side_effect = password_needed()
        clients.append((state, tg))
        return tg

    app = FastAPI()
    app.include_router(login_router(lambda: nullcontext('db'), factory))
    http = TestClient(app)
    headers = {'Authorization': 'Bearer operator-fixture'}
    base = '/api/telegram/login/'
    sent = http.post(base + 'send', headers=headers, json={'phone': '+10000000000'})
    assert sent.headers['Cache-Control'] == 'no-store'
    token = sent.json()['challenge']
    assert http.post(base + 'code', headers=headers, json={'challenge': 'wrong', 'code': '12345'}).status_code == 409
    signed = http.post(base + 'code', headers=headers, json={'challenge': token, 'code': '12345'})
    clients[1][1].sign_in.assert_awaited_once_with(phone='+10000000000', code='12345', phone_code_hash='hash')
    if two_factor:
        assert signed.json()['status'] == 'password_required'
        assert stored == []
        signed = http.post(base + 'password', headers=headers,
                           json={'challenge': token, 'password': 'synthetic-passphrase'})
        clients[2][1].sign_in.assert_awaited_once_with(**{'password': 'synthetic-passphrase'})
    assert signed.json() == {'status': 'signed_in', 'telegramId': '7'}
    assert [state for state, _ in clients] == (['', 'session-0', 'session-1'] if two_factor else ['', 'session-0'])
    assert stored == [('db', 'cipher', 'user', 7, f'session-{len(clients) - 1}')]
    assert all(tg.disconnect.await_count == 1 for _, tg in clients)
    assert http.post(base + 'code', headers=headers, json={'challenge': token, 'code': '12345'}).status_code == 409


@pytest.mark.asyncio
async def test_forward_batch_maps_each_telegram_id_and_classifies_failure():
    fake = SimpleNamespace(forward_messages=AsyncMock(return_value=[SimpleNamespace(id=81), SimpleNamespace(id=83)]))
    transport = TelethonSourceTransport(fake, -100123, 'user:7')
    refs = [SourceRef(24, 6), SourceRef(24, 7)]
    assert [x.message_id for x in await transport.forward('user:7', refs)] == [81, 83]
    fake.forward_messages.assert_awaited_once_with(-100123, [6, 7], from_peer=24)
    fake.forward_messages.side_effect = type('ChatForwardsRestrictedError', (Exception,), {})()
    assert [x.outcome for x in await transport.forward('user:7', refs)] == ['content_protected'] * 2


@pytest.mark.asyncio
async def test_restart_checks_started_receipt_then_sends_only_unstarted_messages():
    from telethon.tl.types import PeerChannel

    store = MemoryIntakeStore()
    ref = SourceRef(24, 6)
    media = Media('video')
    pending = store.register(NewAsset('source', media, ref=ref), 'forward', forward_key(ref)).receipt
    store.start_delivery([pending.id])
    other = SourceRef(24, 7)
    store.register(NewAsset('source', media, ref=other), 'forward', forward_key(other))

    def history(*args, **kwargs):
        return AsyncItems([SimpleNamespace(id=80, fwd_from=SimpleNamespace(from_id=PeerChannel(24), channel_post=6))])

    fake = SimpleNamespace(iter_messages=history, forward_messages=AsyncMock(return_value=[SimpleNamespace(id=83)]))
    worker = IntakeService(store, relay_chat_id=22, source=TelethonSourceTransport(fake, -10022, 'user:7'),
                           recover_pending=True)
    source = Source('s', 'channel', '来源', 24, 'user:7')
    result = await worker.collect(policy_for(source), [SourceMessage(other, media), SourceMessage(ref, media)])
    assert [item.receipt.relay for item in result] == [(22, 80), (22, 83)]
    fake.forward_messages.assert_awaited_once_with(-10022, [7], from_peer=24)


@pytest.mark.asyncio
async def test_restart_checks_resend_marker_even_if_result_was_never_saved():
    from app.intake import resend_key

    ref = SourceRef(24, 6)
    media = Media('video')
    store = MemoryIntakeStore()
    asset = NewAsset('source', media, ref=ref)
    original = store.register(asset, 'forward', forward_key(ref)).receipt
    store.settle(original.id, 'unsupported_form')
    sent = store.register(asset, 'resend', resend_key(ref)).receipt
    store.start_delivery([sent.id])

    def history(relay, *, search, limit):
        assert search == 'wvbsource24m6'
        return AsyncItems([SimpleNamespace(id=81, raw_text=f'原文\n{search}', document=True)])

    fake = SimpleNamespace(iter_messages=history, forward_messages=AsyncMock(), send_file=AsyncMock())
    worker = IntakeService(store, relay_chat_id=22, source=TelethonSourceTransport(fake, -10022, 'user:7'),
                           recover_pending=True)
    source = Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)
    result = await worker.collect(policy_for(source), [SourceMessage(ref, media)])
    assert result[0].receipt.relay == (22, 81)
    fake.forward_messages.assert_not_called()
    fake.send_file.assert_not_called()


def test_job_claim_heartbeat_and_receipt_ids(monkeypatch):
    import app.telegram.worker_api as api

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'operator-fixture')
    monkeypatch.setenv('WVB_TELEGRAM_AGENT_INTERNAL_TOKEN', 'offline-agent-fixture')
    rows = {}
    expired = set()

    class OfflineJobs:
        def __init__(self, conn):
            self.conn = conn

        def enqueue(self, source, ids, **kwargs):
            row = dict(id=uuid4(), source_id=source.id, account=source.account, source_peer=source.peer,
                       message_ids=ids, state='queued', results=[], error=None, lease_token=None)
            rows[row['id']] = row
            return row

        def claimable(self, account):
            return account in ('user:7', 'user:8')

        def get(self, job_id):
            return rows.get(job_id)

        def claim(self, account):
            for row in rows.values():
                if row['account'] == account and (row['state'] == 'queued' or row['id'] in expired):
                    expired.discard(row['id'])
                    row.update(state='claimed', lease_token=uuid4())
                    return row
            return None

        def renew(self, job_id, lease):
            return rows[job_id]['lease_token'] == lease and job_id not in expired

        def finish(self, job_id, lease, state, results, error, retry_after=60):
            if not self.renew(job_id, lease):
                return False
            rows[job_id].update(state=state, results=results, error=error, lease_token=None)
            return True

        def advance_collect_cursors(self, job, **kwargs):
            rows[job['id']]['advanced'] = True

    monkeypatch.setattr(api, 'PgTelegramJobs', OfflineJobs)
    import app.telegram_application as application
    monkeypatch.setattr(application, 'load',
                        lambda *args, **kwargs: application.Application(revision=0, enabled=True))
    monkeypatch.setattr(application, 'get', lambda: application.Application(revision=0, enabled=True))

    class FakeConn:
        class Result:
            def __init__(self, row):
                self.row = row
                self.rowcount = 1

            def __iter__(self):
                return iter(())

            def fetchone(self):
                return self.row

            def fetchall(self):
                return []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql, params=None):
            if 'SELECT revision FROM telegram_application' in sql:
                row = {'revision': 0}
            elif 'pg_try_advisory_xact_lock' in sql:
                row = {'locked': True}
            else:
                row = None
            return self.Result(row)

    def boot():
        app = FastAPI()
        app.include_router(worker_router(FakeConn, SourceRegistry([
            Source('source', 'channel', '来源', -100123, 'user:7'),
            Source('other', 'channel', '另一来源', -100124, 'user:8'),
            Source('offline', 'channel', '暂无会话', -100125, 'user:9')])))
        return TestClient(app)

    http = boot()
    operator = {'Authorization': 'Bearer operator-fixture'}
    internal = {'Authorization': 'Bearer offline-agent-fixture'}
    job = http.post('/api/telegram/jobs', headers=operator, json={'source': 'source', 'ids': [9, 2, 9]}).json()
    assert http.post('/api/telegram/jobs', headers=operator, json={'source': 'offline', 'ids': [2]}).status_code == 409
    large_ids = list(range(10, 130))
    large = http.post('/api/telegram/jobs', headers=operator,
                      json={'source': 'other', 'ids': list(reversed(large_ids))}).json()
    assert large['ids'] == large_ids
    assert http.post('/api/telegram/jobs', headers=operator,
                     json={'source': 'other', 'first': 130, 'last': 132}).json()['ids'] == [130, 131, 132]
    other = http.post('/internal/telegram/claim', headers=internal, json={'account': 'user:8'}).json()
    assert other['source']['id'] == 'other' and other['ids'] == large_ids
    large_results = [{'messageId': item, 'status': 'sent', 'receipt': str(uuid4())} for item in large_ids]
    assert http.post('/internal/telegram/finish', headers=internal,
                     json={**other, 'results': large_results}).status_code == 200
    large_row = next(row for key, row in rows.items() if str(key) == large['id'])
    assert large_row.get('advanced') is True
    assert len(large_row['results']) == len(large_ids)
    assert http.post('/internal/telegram/heartbeat', headers=internal, json={'role': 'agent'}).json() == {'ok': True}
    assert http.post('/internal/telegram/claim', headers=operator, json={'account': 'user:7'}).status_code == 401
    claim = http.post('/internal/telegram/claim', headers=internal, json={'account': 'user:7'}).json()
    assert claim['ids'] == [2, 9]
    assert http.post('/internal/telegram/renew', headers=internal, json=claim).status_code == 200
    http = boot()
    assert http.post('/internal/telegram/claim', headers=internal, json={'account': 'user:7'}).json() is None
    expired.update(rows)
    assert http.post('/internal/telegram/renew', headers=internal, json=claim).status_code == 409
    new_claim = http.post('/internal/telegram/claim', headers=internal, json={'account': 'user:7'}).json()
    assert new_claim['id'] == job['id'] and new_claim['lease'] != claim['lease']
    assert http.post('/internal/telegram/finish', headers=internal, json={**claim, 'error': '旧领取令牌'}).status_code == 409
    receipt = str(uuid4())
    new_claim['results'] = [{'messageId': 2, 'status': 'sent', 'receipt': receipt},
                            {'messageId': 9, 'status': 'unknown', 'receipt': str(uuid4())}]
    assert http.post('/internal/telegram/finish', headers=internal, json=new_claim).status_code == 200
    status = boot().get(f"/api/telegram/jobs/{job['id']}", headers=operator).json()
    assert status['state'] == 'needs_reconcile'
    assert 'lease' not in status and status['receipts'][0] == receipt


def video(message_id, *, group=None, caption='原文'):
    return SimpleNamespace(id=message_id, grouped_id=group, raw_text=caption, fwd_from=None, reply_to=None,
                           date=datetime(2026, 12, 10, 0, 0, message_id % 60, tzinfo=UTC),
                           document=SimpleNamespace(size=250, mime_type='video/mp4'), video=True,
                           file=SimpleNamespace(name='例.mp4', duration=2), media='媒体', chat=None)


class AsyncItems:
    def __init__(self, items):
        self.items = iter(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self.items)
        except StopIteration:
            raise StopAsyncIteration from None


def test_history_pages_apply_ranges_and_open_only_the_configured_user(monkeypatch):
    from app.telegram import history

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'operator-fixture')
    monkeypatch.setattr(history, 'HISTORY_SCAN_LIMIT', 3)
    opened, requests = [], []
    messages = [video(i, group=-4) for i in range(12, 1, -1)]
    for message in messages[:4]:
        message.document = None

    def iterate(peer, **kwargs):
        requests.append((peer, kwargs))
        return AsyncItems(m for m in messages if kwargs.get('offset_id', 2**31) > m.id > kwargs['min_id'])

    @asynccontextmanager
    async def open_user(db, account):
        opened.append(account)
        yield SimpleNamespace(get_entity=AsyncMock(return_value='来源'), iter_messages=iterate)

    class BindConn:
        def execute(self, sql, params=None):
            return SimpleNamespace(fetchone=lambda: {'revision': 0})

    class BindDB:
        def __enter__(self):
            return BindConn()

        def __exit__(self, *args):
            return False

    app = FastAPI()
    app.include_router(worker_router(lambda: BindDB(), SourceRegistry([Source('s', 'channel', '来源', 24, 'user:8')]),
                                     open_user=open_user))
    http = TestClient(app)
    headers = {'Authorization': 'Bearer operator-fixture'}
    path = '/api/telegram/sources/s/history'
    assert http.get(path).status_code == 401
    assert http.get(path.replace('/s/', '/unknown/'), headers=headers).status_code == 404
    assert http.get(path, params={'start': '2026-12-10T00:00:00'}, headers=headers).status_code == 422
    params = {'first': 4, 'last': 11, 'start': '2026-12-10T00:00:05Z', 'end': '2026-12-10T00:00:07Z', 'limit': 2}
    page = http.get(path, params=params, headers=headers)
    assert page.headers['Cache-Control'] == 'private, no-store'
    first_page = page.json()
    binding = first_page.pop('binding')
    assert binding and len(binding) == 64
    assert first_page['source'] == 's' and first_page['topic'] == ''
    assert [i['messageId'] for i in first_page['items']] == [7, 6, 5]
    assert first_page['next'] is None and first_page['scan']['videos'] == 3
    second = http.get(path, params={**params, 'before': 9}, headers=headers).json()
    assert [i['messageId'] for i in second['items']] == [7, 6, 5]
    assert [i['albumGroupId'] for i in second['items']] == ['-4', '-4', '-4']
    assert second['next'] is None
    assert opened == ['user:8'] * 2
    assert requests and requests[0][0] == '来源'


def test_history_pages_ascending_order_and_cursor_validation(monkeypatch):
    from app.telegram import history

    monkeypatch.setenv('WVB_TELEGRAM_ENABLED', '1')
    monkeypatch.setenv('WVB_TELEGRAM_OPERATOR_TOKEN', 'operator-fixture')
    monkeypatch.setattr(history, 'HISTORY_SCAN_LIMIT', 10)
    messages = [video(i) for i in range(1, 8)]

    def iterate(peer, **kwargs):
        ordered = messages if kwargs.get('reverse') else list(reversed(messages))
        min_id = kwargs.get('min_id', 0)
        max_id = kwargs.get('max_id', 2**31)
        return AsyncItems(m for m in ordered if min_id < m.id < max_id)

    @asynccontextmanager
    async def open_user(db, account):
        yield SimpleNamespace(get_entity=AsyncMock(return_value='来源'), iter_messages=iterate)

    class BindConn:
        def execute(self, sql, params=None):
            return SimpleNamespace(fetchone=lambda: {'revision': 0})

    class BindDB:
        def __enter__(self):
            return BindConn()

        def __exit__(self, *args):
            return False

    app = FastAPI()
    app.include_router(worker_router(lambda: BindDB(), SourceRegistry([Source('s', 'channel', '来源', 24, 'user:8')]),
                                     open_user=open_user))
    http = TestClient(app)
    headers = {'Authorization': 'Bearer operator-fixture'}
    path = '/api/telegram/sources/s/history'
    assert http.get(path, params={'order': 'asc', 'before': 5}, headers=headers).status_code == 422
    assert http.get(path, params={'order': 'desc', 'after': 2}, headers=headers).status_code == 422
    p1 = http.get(path, params={'order': 'asc', 'first': 2, 'last': 6, 'limit': 2}, headers=headers).json()
    assert [i['messageId'] for i in p1['items']] == [2, 3]
    assert p1['next'] == 3
    p2 = http.get(path, params={'order': 'asc', 'first': 2, 'last': 6, 'limit': 2, 'after': p1['next']}, headers=headers).json()
    assert [i['messageId'] for i in p2['items']] == [4, 5]
    assert p2['next'] == 5
    p3 = http.get(path, params={'order': 'asc', 'first': 2, 'last': 6, 'limit': 2, 'after': p2['next']}, headers=headers).json()
    assert [i['messageId'] for i in p3['items']] == [6]
    assert p3['next'] is None


@pytest.mark.asyncio
async def test_relay_scan_records_non_media_progress_and_uses_only_configured_account(monkeypatch):
    from app import agent_entry

    recorded = []
    video_message = video(52)
    video_message.document.id, video_message.sender_id = 78, None
    text_message = SimpleNamespace(id=53, document=None)

    class Inbox:
        def __init__(self, _):
            pass

        def relay_due(self, relay):
            return {'last_message_id': 51}

        def relay_page(self, *args):
            recorded.append(('page', args))

        def relay_retry(self, *args):
            recorded.append(('retry', args))

        def drain_relay(self, relay):
            recorded.append(('drain', relay))

    def iterate(peer, **kwargs):
        assert peer == '中转' and kwargs == {'min_id': 51, 'reverse': True, 'limit': 100}
        return AsyncItems([video_message, text_message])

    @asynccontextmanager
    async def open_user(connection, account):
        assert account == 'user:7'
        yield SimpleNamespace(get_input_entity=AsyncMock(return_value='中转'), iter_messages=iterate)

    conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: {'locked': True}))
    monkeypatch.setattr(agent_entry, 'PgInbox', Inbox)
    await agent_entry.reconcile_relay(lambda: nullcontext(conn), -1000000000022, 'user:7', open_user=open_user)
    assert recorded[0][1][2] == 53
    media, = recorded[0][1][1]
    assert media[0] == 52 and media[1]['document_id'] == 78
    assert recorded[1:] == [('retry', (-1000000000022, 60)), ('drain', -1000000000022)]


@pytest.mark.asyncio
async def test_agent_polls_every_configured_source_account_without_a_default_account(monkeypatch):
    import asyncio

    from app import agent_entry
    from app.telegram import worker_api

    for name, value in {'WVB_TELEGRAM_ENABLED': '1', 'WVB_TELEGRAM_AGENT_INTERNAL_TOKEN': 'offline-agent-fixture',
                        'WVB_TELEGRAM_RELAY': '22', 'WVB_DATABASE_URL': 'offline-fixture'}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv('WVB_TELEGRAM_ACCOUNT_ID', raising=False)
    monkeypatch.setattr(agent_entry, 'load_sources', lambda: [Source('s', 'channel', '来源', 24, 'user:8'),
                                                             Source('t', 'group', '来源', 25, 'user:9')])
    monkeypatch.setattr(agent_entry.SourceStore, 'all', lambda _: [])
    monkeypatch.setattr(agent_entry, 'connect', lambda _: SimpleNamespace(close=lambda: None))
    events = []
    stop = asyncio.Event()

    class Jobs:
        def __init__(self, _):
            pass

        def advertise(self, accounts):
            events.append(('advertise', accounts))

        def fail_unrouted(self, sources, **kwargs):
            assert {item['account'] for item in sources} == {'user:8', 'user:9'}

    async def call(action, data):
        events.append((action, data['account']))
        if sum(name == 'claim' for name, _ in events) == 2:
            stop.set()

    async def heartbeat(action, data, *, role):
        assert (action, data, role) == ('heartbeat', {'role': 'agent', 'ready': True}, 'agent')
        events.append((action, role))

    monkeypatch.setattr(agent_entry, 'PgTelegramJobs', Jobs)
    monkeypatch.setattr(agent_entry, 'call', call)
    monkeypatch.setattr(worker_api, 'call', heartbeat)
    monkeypatch.setattr(agent_entry, 'wait_for_worker_auth', AsyncMock(return_value=True))
    await asyncio.wait_for(agent_entry.run(stop), 2)
    assert events == [('advertise', ['user:8', 'user:9']), ('heartbeat', 'agent'),
                      ('claim', 'user:8'), ('claim', 'user:9')]


@pytest.mark.asyncio
async def test_collector_orders_album_and_resends_only_unsupported_members():
    from pathlib import Path

    from app.agent_entry import collect_job

    rejected = type('MediaInvalidError', (Exception,), {})
    fake_messages = [video(7, group=1), video(9), video(6, group=1)]
    requests = []

    async def forward(relay, ids, from_peer):
        requests.append(ids)
        if ids == [6, 7]:
            return [SimpleNamespace(id=80), SimpleNamespace(id=83)]
        raise rejected()

    async def download(message, file):
        target = Path(file) / 'original.mp4'
        target.write_bytes(b'video')
        requests.append(message.id)
        return str(target)

    async def send(relay, file, *, caption, parse_mode):
        assert Path(file).read_bytes() == b'video'
        marker = caption.splitlines()[-1]
        assert marker.startswith('wvbsource24m9r')
        assert store.receipt('src:24:9:resend').ticket == marker
        requests.append(file)
        return SimpleNamespace(id=84)

    tg = SimpleNamespace(get_entity=AsyncMock(return_value='来源'), get_input_entity=AsyncMock(return_value='中转'),
                         get_messages=AsyncMock(side_effect=[fake_messages, fake_messages[1]]), forward_messages=forward,
                         download_media=download, send_file=send)
    store = MemoryIntakeStore()
    source = Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)
    from dataclasses import asdict

    checkpoints = []
    result = await collect_job(store, tg, -1000000000022, {'source': asdict(source), 'ids': [9, 7, 6, 8]},
                               checkpoint=checkpoints.append)
    assert [(item['messageId'], item['status']) for item in result] == [(6, 'sent'), (7, 'sent'), (8, 'missing_media'), (9, 'sent')]
    assert requests[:3] == [[6, 7], [9], 9]
    assert not Path(requests[3]).exists()
    assert [item.album.index for item in store.album(24, 1)] == [1, 2]
    assert [len(items) for items in checkpoints] == [2, 3, 4]
    assert checkpoints[-1] == result


@pytest.mark.asyncio
async def test_collecting_one_album_member_keeps_the_album_caption(monkeypatch):
    from dataclasses import asdict
    from telethon.types import PeerChannel
    from telethon import utils
    from app import agent_entry
    from app.intake import Sent

    selected = video(7, group=1, caption='')
    selected.document.id=42
    captioned = video(6, group=1, caption='相册作品标题\n相册简介')
    selected.chat_id=utils.get_peer_id(PeerChannel(24))
    tg = SimpleNamespace(get_messages=AsyncMock(return_value=[selected]),
                         iter_messages=lambda *args, **kwargs: AsyncItems([selected, captioned]))
    transport=SimpleNamespace(peers={}, source_media={}, prepare_resend=lambda ref: 'unused',
                              forward=AsyncMock(return_value=[Sent('sent',80)]))
    monkeypatch.setattr(agent_entry,'resolve_source',AsyncMock(return_value=PeerChannel(24)))
    monkeypatch.setattr(agent_entry,'relay_peer',AsyncMock(return_value=PeerChannel(22)))
    monkeypatch.setattr(agent_entry,'TelethonSourceTransport',lambda *args: transport)
    source = Source('s', 'channel', '来源', 24, 'user:7')
    store = MemoryIntakeStore()
    result, = await agent_entry.collect_job(store, tg, -1000000000022, {'source': asdict(source), 'ids': [7]})
    assert result['status'] == 'sent'
    receipt = store.receipt(forward_key(SourceRef(24, 7)))
    assert store.asset(receipt.asset_id).media.caption == '相册作品标题\n相册简介'
    transport.forward.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['sent', 'unknown', 'interrupted'])
async def test_bot_copy_persists_attempt_and_never_repeats_on_restart(monkeypatch, outcome):
    from telethon.tl.types import InputDocument, InputMediaDocument

    from app import bot_entry

    reference = InputMediaDocument(InputDocument(42, 99, b'fixture'))
    monkeypatch.setattr(bot_entry.utils, 'get_input_media', lambda _: reference)
    row = {}

    class Inbox:
        def receive(self, kind, bot_id, chat_id, message_id, payload, **kwargs):
            row.update(kind=kind, bot_id=bot_id, chat_id=chat_id, message_id=message_id, payload=payload, **kwargs)

        def prepare_dm(self, event, marker):
            if 'marker' not in row:
                row['marker'] = marker
                return 1

        def settle_dm(self, event, receipt_id, sent):
            if outcome == 'interrupted':
                raise OSError('落库中断')
            row['status'] = sent.outcome

    message = video(30)
    message.document.id, message.noforwards = 42, False
    event = SimpleNamespace(is_private=True, is_channel=False, out=False, sender_id=110, chat_id=110, id=30,
                            message=message)
    bot_entry.record_update(Inbox(), event, 7, {111}, -10022)
    assert not row
    bot_entry.record_update(Inbox(), event, 7, {110}, -10022)
    assert row['media_ref'] == bytes(reference)
    tg = SimpleNamespace(get_input_entity=AsyncMock(return_value='中转'),
                         send_file=AsyncMock(return_value=SimpleNamespace(id=52)))
    if outcome == 'unknown':
        tg.send_file.side_effect = TimeoutError
    if outcome == 'interrupted':
        with pytest.raises(OSError):
            await bot_entry.deliver_dm(Inbox(), tg, row, {110}, -10022)
    else:
        await bot_entry.deliver_dm(Inbox(), tg, row, {110}, -10022)
    await bot_entry.deliver_dm(Inbox(), tg, row, {110}, -10022)
    assert tg.send_file.await_count == 1
    args, kwargs = tg.send_file.await_args
    assert args[0] == '中转' and bytes(args[1]) == bytes(reference)
    assert kwargs == {'caption': f"原文\n{row['marker']}", 'parse_mode': None}
    assert row.get('status') == (None if outcome == 'interrupted' else outcome)


@pytest.mark.asyncio
async def test_source_lookup_miss_keeps_task_reconcilable_without_resending():
    ref = SourceRef(24, 6)
    media = Media('video')
    store = MemoryIntakeStore()
    receipt = store.register(NewAsset('source', media, ref=ref), 'forward', forward_key(ref)).receipt
    store.start_delivery([receipt.id])
    tg = SimpleNamespace(iter_messages=lambda *args, **kwargs: AsyncItems([]), forward_messages=AsyncMock())
    service = IntakeService(store, relay_chat_id=22, source=TelethonSourceTransport(tg, -10022, 'user:7'),
                            recover_pending=True)
    source = Source('s', 'channel', '来源', 24, 'user:7', allow_copy_media=True)
    current, = await service.collect(policy_for(source), [SourceMessage(ref, media)])
    assert current.receipt.status == 'unknown'
    tg.forward_messages.assert_not_called()


@pytest.mark.asyncio
async def test_bot_reopens_saved_encrypted_session_instead_of_creating_another(monkeypatch):
    from app.telegram import runtime

    written = []
    tg = SimpleNamespace(start=AsyncMock(), get_me=AsyncMock(return_value=SimpleNamespace(id=7, bot=True)),
                         disconnect=AsyncMock(), session=SimpleNamespace(save=lambda: 'session-fixture'))
    fake_client = []
    monkeypatch.setattr(runtime, 'client', lambda session, **kwargs: fake_client.append(session) or tg)
    monkeypatch.setattr(runtime, 'SessionCipher', SimpleNamespace(from_env=lambda: 'cipher-fixture'))
    monkeypatch.setattr(runtime, 'lock_session', lambda _conn, account: fake_client.append(account))
    monkeypatch.setattr(runtime, 'load_session', lambda *_args: written[0][-1] if written else None)
    monkeypatch.setattr(runtime, 'save_session', lambda *args: written.append(args))

    async with runtime.authorized_bot(lambda: nullcontext('db'), '7:bot-fixture', 7):
        pass
    async with runtime.authorized_bot(lambda: nullcontext('db'), '7:bot-fixture', 7):
        pass
    assert fake_client == ['bot:7', '', 'bot:7', 'session-fixture']
    assert written == [('db', 'cipher-fixture', 'bot', 7, 'session-fixture')]
    assert tg.disconnect.await_count == 2


@pytest.mark.asyncio
async def test_bot_clears_relay_markers_instead_of_user_account(monkeypatch):
    from telethon import errors, types
    from app import bot_entry
    from app.telegram.inbox import PgInbox

    assert not hasattr(TelethonSourceTransport, 'clear_copy_marker')

    marker1 = 'wvbsource24m1c0123456789abcdefd9b0123456789abcdef01234567n1p1'
    marker2 = 'wvbbot0123456789abcdef0123456789abcdef'
    bold = types.MessageEntityBold(offset=0, length=2)
    trailing = types.MessageEntityCode(offset=3, length=len(marker1))
    assert bot_entry.strip_relay_marker(f'标题\n{marker1}', [bold, trailing], marker1) == ('标题', [bold])
    assert bot_entry.strip_relay_marker(marker2, [], marker2) == ('', [])
    assert bot_entry.strip_relay_marker('用户已手动改标题', [], marker1) is None

    receipt_sent = SimpleNamespace(status='sent', ticket=marker1, lane='forward')
    assert PgInbox._relay_cleanup_marker({'media': {'caption': f'标题\n{marker1}'}}, receipt_sent) == marker1
    assert PgInbox._relay_cleanup_marker({'media': {'caption': '普通说明'}}, receipt_sent) is None
    assert PgInbox._relay_cleanup_marker({'media': {'caption': f'标题\n{marker1}'}},
                                         SimpleNamespace(status='sent', ticket=None, lane='relay')) is None
    assert PgInbox._relay_cleanup_marker({'media': {'caption': f'标题\n{marker1}'}},
                                         SimpleNamespace(status='sent', ticket=marker1, lane='relay')) is None

    edited, cleared = [], []
    msg1 = SimpleNamespace(id=10, raw_text=f'标题\n{marker1}', entities=[bold, trailing])
    msg2 = SimpleNamespace(id=11, raw_text='已人工改标题', entities=[])
    msg3 = SimpleNamespace(id=12, raw_text=marker2, entities=[])

    async def fake_edit(peer, message_id, text, *, formatting_entities=None, parse_mode=None):
        if message_id == 12:
            exc = errors.FloodWaitError(request=None, capture=17)
            exc.seconds = 17
            raise exc
        edited.append((peer, message_id, text, formatting_entities, parse_mode))

    monkeypatch.setattr(bot_entry, 'relay_peer', AsyncMock(return_value='relay-peer'))
    bot_client = SimpleNamespace(
        get_messages=AsyncMock(side_effect=lambda peer, *, ids: {10: msg1, 11: msg2, 12: msg3}[ids]),
        edit_message=AsyncMock(side_effect=fake_edit),
    )
    inbox = SimpleNamespace(clear_marker_cleanup=lambda chat, mid: cleared.append((chat, mid)))
    cooldown = await bot_entry.clear_relay_markers(
        bot_client, inbox, -10022,
        [{'message_id': 10, 'marker': marker1}, {'message_id': 11, 'marker': marker1}, {'message_id': 12, 'marker': marker2}],
    )
    assert cooldown == 17
    assert edited == [('relay-peer', 10, '标题', [bold], None)]
    # msg1 cleaned, msg2 skipped (already edited by user), msg3 stays pending after FloodWait
    assert cleared == [(-10022, 10), (-10022, 11)]
    assert [call.kwargs['ids'] for call in bot_client.get_messages.await_args_list] == [10, 11, 12]


@pytest.mark.asyncio
async def test_bot_marker_cleanup_defers_temporary_errors_and_skips_permanent_ones(monkeypatch):
    from telethon import errors, types
    from app import bot_entry

    marker = 'wvbbot0123456789abcdef0123456789abcdef'
    bold = types.MessageEntityBold(offset=0, length=2)
    edited, cleared, deferred = [], [], []
    messages = {
        10: TimeoutError('临时读取失败'),
        11: SimpleNamespace(id=11, raw_text=f'标题\n{marker}', entities=[bold]),
        12: SimpleNamespace(id=12, raw_text=f'另一标题\n{marker}', entities=[]),
        13: SimpleNamespace(id=13, raw_text=f'权限标题\n{marker}', entities=[]),
    }

    async def fake_get(peer, *, ids):
        value = messages[ids]
        if isinstance(value, Exception):
            raise value
        return value

    async def fake_edit(peer, message_id, text, *, formatting_entities=None, parse_mode=None):
        if message_id == 12:
            raise OSError('临时编辑失败')
        if message_id == 13:
            raise errors.MessageAuthorRequiredError(request=None)
        edited.append((peer, message_id, text, formatting_entities))

    monkeypatch.setattr(bot_entry, 'relay_peer', AsyncMock(return_value='relay-peer'))
    bot_client = SimpleNamespace(get_messages=AsyncMock(side_effect=fake_get),
                                 edit_message=AsyncMock(side_effect=fake_edit))
    inbox = SimpleNamespace(clear_marker_cleanup=lambda chat, mid: cleared.append((chat, mid)),
                            defer_marker_cleanup=lambda chat, mid, seconds: deferred.append((chat, mid, seconds)))
    cooldown = await bot_entry.clear_relay_markers(
        bot_client, inbox, -10022,
        [{'message_id': mid, 'marker': marker} for mid in (10, 11, 12, 13)])
    assert cooldown == 0
    assert edited == [('relay-peer', 11, '标题', [bold])]
    assert deferred == [(-10022, 10, 60), (-10022, 12, 60)]
    assert cleared == [(-10022, 11), (-10022, 13)]


@pytest.mark.asyncio
async def test_bot_marker_cleanup_cools_down_when_relay_peer_is_forbidden(monkeypatch):
    from telethon import errors
    from app import bot_entry

    monkeypatch.setattr(bot_entry, 'relay_peer', AsyncMock(side_effect=errors.ChatForbiddenError(request=None)))
    bot_client = SimpleNamespace(get_messages=AsyncMock(), edit_message=AsyncMock())
    inbox = SimpleNamespace(clear_marker_cleanup=AsyncMock(), defer_marker_cleanup=AsyncMock())
    assert await bot_entry.clear_relay_markers(bot_client, inbox, -10022,
                                               [{'message_id': 10, 'marker': 'marker'}]) == 60
    bot_client.get_messages.assert_not_awaited()
    inbox.clear_marker_cleanup.assert_not_called()
    inbox.defer_marker_cleanup.assert_not_called()
    monkeypatch.setattr(bot_entry, 'relay_peer', AsyncMock(side_effect=TimeoutError('peer timeout')))
    assert await bot_entry.clear_relay_markers(bot_client, inbox, -10022,
                                               [{'message_id': 10, 'marker': 'marker'}]) == 60


def test_pending_marker_cleanups_only_returns_due_rows_and_defer_keeps_marker():
    from app.telegram.inbox import PgInbox

    calls = []

    class Conn:
        def execute(self, sql, params=None):
            calls.append((sql, params))
            return SimpleNamespace(fetchall=lambda: [])

    inbox = PgInbox(Conn())
    assert inbox.pending_marker_cleanups(-10022) == []
    inbox.defer_marker_cleanup(-10022, 10, 60)
    assert 'next_attempt_at <= clock_timestamp()' in calls[0][0]
    assert 'ORDER BY next_attempt_at, message_id' in calls[0][0]
    assert 'make_interval' in calls[1][0] and "payload - 'marker_cleanup'" not in calls[1][0]
    assert calls[1][1] == (60, -10022, 10)
