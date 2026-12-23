import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.telegram import jobs as jobs_module
from app.telegram import listen
from app.topics import Source


def source(topic='55'):
    return Source(id='s', kind='group', name='测试群', peer=-1000000000123, account='user:7', forum=True, topic_id=topic)


def test_peer_and_topic_scope():
    assert listen.parse_peer('-1001234567890') == 1234567890
    assert listen.parse_peer('-42') == 42
    assert listen.topic_scope(source('55')) == 55
    assert listen.topic_scope(source('all')) == 0
    assert listen.topic_scope(source(None)) == 0


def test_progress_inherits_group_mode_and_overrides():
    group_on = dict(mode='on', collect_cursor=10, listen_cursor=20, listen_seeded=True,
                    listen_error=None, listen_checked_at=None)
    assert listen._format(123, 0, group_on, group_on)['effectiveListen'] is True
    inherited = listen._format(123, 55, None, group_on)
    assert inherited['listenMode'] == 'inherit' and inherited['effectiveListen'] is True
    off = dict(group_on, mode='off')
    assert listen._format(123, 55, off, group_on)['effectiveListen'] is False
    on = dict(group_on, mode='on')
    assert listen._format(123, 55, on, off)['effectiveListen'] is True


@contextmanager
def _transaction():
    yield


class FakeConnection:
    def __init__(self):
        self.listen_updates = []
        self.seeded = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def transaction(self):
        return _transaction()

    def execute(self, sql, params=None):
        if 'SELECT 1 FROM telegram_intake_jobs' in sql:
            return SimpleNamespace(fetchone=lambda: None)
        if 'pg_try_advisory_xact_lock_shared' in sql:
            return SimpleNamespace(fetchone=lambda: {'locked': True})
        if 'pg_try_advisory_xact_lock' in sql:
            return SimpleNamespace(fetchone=lambda: {'locked': True})
        if 'FROM console_sources' in sql:
            return SimpleNamespace(fetchone=lambda: None)
        if 'FROM telegram_listen_progress' in sql:
            row = dict(chat_id=123, topic_id=55, mode='on', listen_cursor=100,
                       listen_seeded=self.seeded, catchup_until=0, collect_cursor=0,
                       listen_error=None, listen_checked_at=None)
            return SimpleNamespace(fetchall=lambda: [row], fetchone=lambda: row, rowcount=1)
        if 'UPDATE telegram_listen_progress SET listen_cursor' in sql:
            self.listen_updates.append(params)
        if sql.strip().startswith('SELECT clock_timestamp()'):
            return SimpleNamespace(fetchone=lambda: {'t': datetime.now(timezone.utc)})
        return SimpleNamespace(fetchall=lambda: [], rowcount=1)


CONN = FakeConnection()


def connection():
    return CONN


@pytest.mark.asyncio
async def test_poll_source_enqueues_new_media_and_seeds_without_backfill(monkeypatch):
    recorded = []
    message = SimpleNamespace(
        id=101, grouped_id=None, photo=None,
        document=SimpleNamespace(size=123, mime_type='video/mp4'), video=True,
        file=SimpleNamespace(name='clip.mp4', duration=2, size=123), raw_text='说明',
        reply_to=SimpleNamespace(forum_topic=True, reply_to_top_id=55, reply_to_msg_id=None),
    )

    class Tg:
        async def iter_messages(self, peer, **kwargs):
            if kwargs.get('limit') == 1 and 'min_id' not in kwargs:
                yield SimpleNamespace(id=555)
                return
            if kwargs.get('reverse'):
                yield message

    async def resolve_source(tg, configured):
        return 'peer'

    class FakeJobs:
        def __init__(self, conn):
            pass

        def enqueue(self, configured, ids, *, auto_listen=False, **kwargs):
            recorded.append(('enqueue', configured.id, ids, auto_listen))
            return {'id': 1}

    monkeypatch.setattr(listen, 'resolve_source', resolve_source)
    monkeypatch.setattr(listen, '_save_listen',
                        lambda conn, chat, topic, *, cursor, seeded: recorded.append(('save', chat, topic, cursor, seeded)))
    monkeypatch.setattr(jobs_module, 'PgTelegramJobs', FakeJobs)

    info = dict(chat='123', topic=55, collectCursor=0, listenCursor=100, listenSeeded=True,
                listenMode='on', effectiveListen=True, groupListen=False, listenError=None, listenCheckedAt=None)
    CONN.listen_updates.clear()
    assert await listen.poll_source(connection, Tg(), source(), info, batch=50, peers={}) == 1
    assert ('enqueue', 's', [101], True) in recorded
    assert (101, 101, 101, 101, 123, 55) in CONN.listen_updates

    recorded.clear()
    CONN.listen_updates.clear()
    CONN.seeded = False
    assert await listen.poll_source(connection, Tg(), source(), dict(info, listenSeeded=False, listenCursor=0),
                                    batch=50, peers={}) == 0
    assert recorded == []
    assert (555, False, 555, 0, 0, 123, 55) in CONN.listen_updates


def test_media_for_rejects_web_previews_and_service_photos():
    from telethon.tl import types
    from telethon.tl.custom.message import Message

    from app.telegram.worker_api import media_for

    photo = types.Photo(id=1, access_hash=2, file_reference=b'', date=None, sizes=[], dc_id=1)
    webpage = types.WebPage(id=3, url='https://example.com', display_url='example.com', hash=1, photo=photo)
    preview = Message(id=1, peer_id=types.PeerChannel(2), message='preview',
                      media=types.MessageMediaWebPage(webpage=webpage))
    service = Message(id=2, peer_id=types.PeerChannel(2), action=types.MessageActionChatEditPhoto(photo=photo))
    actual = Message(id=3, peer_id=types.PeerChannel(2), message='原图',
                     media=types.MessageMediaPhoto(photo=photo))
    assert preview.photo is photo and service.photo is photo
    assert media_for(preview) is None
    assert media_for(service) is None
    assert media_for(actual).kind == 'photo'


@pytest.mark.asyncio
async def test_group_seed_keeps_pending_topic_album_for_catchup():
    class Result:
        def __init__(self, rows):
            self.rows = list(rows)

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def fetchall(self):
            return list(self.rows)

    rows = {
        (123, 0): dict(mode='on', listen_cursor=0, listen_seeded=False, catchup_until=0,
                       catchup_latest=0, deferred=[], collect_cursor=0, listen_error=None,
                       listen_checked_at=None, source_account='user:7', revision=1, tail_album={}),
        (123, 55): dict(mode='on', listen_cursor=100, listen_seeded=True, catchup_until=0,
                        catchup_latest=0, deferred=[], collect_cursor=0, listen_error=None,
                        listen_checked_at=None, source_account='user:7', revision=1, tail_album={}),
    }
    tail_writes = []

    class SeededConnection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def transaction(self):
            return _transaction()

        def execute(self, sql, params=None):
            if 'pg_try_advisory_xact_lock' in sql:
                return Result([{'locked': True}])
            if 'FROM console_sources' in sql:
                return Result([dict(kind='group', peer=-1000000000123, account='user:7', forum=True, topic_id=None)])
            if 'INSERT INTO telegram_listen_progress' in sql:
                return Result([])
            if sql.startswith('SELECT mode, listen_cursor, listen_seeded, catchup_until, deferred'):
                return Result([rows[(params[0], params[1])]])
            if sql.startswith('SELECT mode, listen_cursor, listen_seeded, catchup_until '):
                return Result([rows[(params[0], params[1])]])
            if 'SELECT tail_album' in sql and 'FOR UPDATE' in sql:
                return Result([{'tail_album': rows[(params[0], 0)]['tail_album']}])
            if 'SET listen_cursor = GREATEST(listen_cursor, %s), listen_seeded = true, catchup_until = CASE' in sql:
                row = rows[(params[2], params[3])]
                row['listen_cursor'] = max(row['listen_cursor'], params[0])
                row['listen_seeded'] = True
                return Result([])
            if 'SET catchup_until = GREATEST(catchup_until, %s)' in sql:
                for (chat, topic), row in rows.items():
                    if chat == params[1] and topic > 0 and row['listen_seeded'] and row['mode'] != 'off' \
                            and row['listen_cursor'] < params[2]:
                        row['catchup_until'] = max(row['catchup_until'], params[0])
                return Result([])
            if 'SET listen_cursor = GREATEST(listen_cursor, %s), listen_seeded = true, updated_at' in sql:
                for (chat, topic), row in rows.items():
                    if chat == params[1] and topic > 0 and not row['listen_seeded'] and row['mode'] != 'off':
                        row['listen_cursor'] = max(row['listen_cursor'], params[0])
                        row['listen_seeded'] = True
                return Result([])
            if 'SET tail_album' in sql:
                tail_writes.append(params)
                return Result([])
            return Result([])

    reply = SimpleNamespace(forum_topic=True, reply_to_top_id=55, reply_to_msg_id=None)

    class Tg:
        async def iter_messages(self, peer, **kwargs):
            if kwargs.get('limit') == 1:
                yield SimpleNamespace(id=102, grouped_id=7, reply_to=reply)
            else:
                yield SimpleNamespace(id=102, grouped_id=7, reply_to=reply)
                yield SimpleNamespace(id=101, grouped_id=7, reply_to=reply)

    seeded = Source(id='s', kind='group', name='测试群', peer=-1000000000123,
                    account='user:7', forum=True)
    info = dict(listenCursor=0, listenSeeded=False)
    assert await listen.poll_source(lambda: SeededConnection(), Tg(), seeded, info, batch=50,
                                    peers={seeded.peer: 'peer'}) == 0
    assert rows[(123, 55)]['listen_cursor'] == 100
    assert rows[(123, 55)]['catchup_until'] == 102
    assert tail_writes == []


def test_auto_termination_settles_unstarted_and_keeps_started(monkeypatch):
    from dataclasses import asdict

    from app import agent_entry
    from app.topics import Source

    forward_pending, resend_pending = uuid4(), uuid4()
    kept = uuid4()
    rows = [
        {'source_message_id': 1, 'receipt': str(uuid4()), 'status': 'sent', 'attempt_started': True},
        {'source_message_id': 2, 'receipt': str(kept), 'status': 'pending', 'attempt_started': True},
    ]
    settled = []

    class Connection:
        def execute(self, sql, params=None):
            if 'SELECT r.id, r.lane, a.source_message_id FROM intake_receipts' in sql:
                return SimpleNamespace(fetchall=lambda: [
                    {'id': forward_pending, 'lane': 'forward', 'source_message_id': 1},
                    {'id': resend_pending, 'lane': 'resend', 'source_message_id': 2},
                ])
            if 'FROM telegram_intake_jobs' in sql:
                return SimpleNamespace(fetchall=lambda: [])
            if 'SELECT DISTINCT ON' in sql:
                return SimpleNamespace(fetchall=lambda: list(rows))
            raise AssertionError(sql)

    class Store:
        def __init__(self, conn):
            pass

        def settle(self, receipt_id, status, *, error=None):
            settled.append((receipt_id, status, error))

    monkeypatch.setattr(agent_entry, 'PgIntakeStore', Store)
    source = Source('s', 'channel', '来源', 24, 'user:7')
    task = {'source': asdict(source), 'ids': [1, 2], 'results': []}
    result = agent_entry.auto_termination_results(Connection(), task, '自动监听已关闭，未发送。')
    assert settled == [(forward_pending, 'absent', '自动监听已关闭，未发送。'),
                       (resend_pending, 'absent', '自动监听已关闭，未发送。')]
    assert [item['status'] for item in result] == ['sent', 'pending']
    assert result[1]['receipt'] == str(kept)
