"""收片任务 SQL 集成用例。只有指定一次性测试库才创建专用 schema。"""
from contextlib import contextmanager
from dataclasses import asdict
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from psycopg import sql
import pytest

from app.db import connect
from app.agent_entry import collect_job
from app.intake import Album, BotRef, Media, NewAsset, PgIntakeStore, RelayEvent, SourceRef, dm_key, forward_key
from app.intake.store import AssetQuery
from app.migrate import discover
from app.telegram.inbox import PgInbox
from app.telegram.jobs import PgOriginalJobs, PgTelegramJobs
from app.topics import Source
from tests.test_telegram_runtime import video


@pytest.fixture
def database():
    url = os.environ.get('WVB_TEST_DATABASE_URL')
    if not url:
        pytest.skip('未配置一次性 PostgreSQL 测试库')
    name = sql.Identifier(f'wvb_telegram_test_{uuid4().hex}')

    @contextmanager
    def connection():
        with connect(url) as conn:
            conn.execute(sql.SQL('SET search_path TO {}').format(name))
            conn.execute("SET statement_timeout = '5s'")
            yield conn

    with connect(url) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(name))
        try:
            with connection() as conn, conn.transaction():
                for _, _, migration in discover():
                    conn.execute(migration)
            yield connection
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(name))


def test_restarted_worker_reclaims_only_expired_jobs_and_preserves_attempt(database):
    source = Source('s', 'channel', '来源', 24, 'user:7')
    ref = SourceRef(24, 4)
    key = forward_key(ref)
    with database() as conn:
        repo = PgTelegramJobs(conn)
        assert repo.enqueue(source, [4])['state'] == 'queued'
        old = repo.claim(source.account)
        store = PgIntakeStore(conn)
        receipt = store.register(NewAsset('source', Media('video'), ref=ref), 'forward', key).receipt
        assert store.start_delivery([receipt.id]) == {receipt.id}

    with database() as conn:
        repo = PgTelegramJobs(conn)
        assert repo.claim(source.account) is None
        conn.execute("UPDATE telegram_intake_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (old['id'],))
        assert not repo.renew(old['id'], old['lease_token'])
        new = repo.claim(source.account)
        assert new['id'] == old['id'] and new['lease_token'] != old['lease_token']
        store = PgIntakeStore(conn)
        assert store.receipt(key).attempt_started
        assert not store.start_delivery([receipt.id])
        assert not repo.checkpoint(old['id'], old['lease_token'], [])
        assert not repo.finish(old['id'], old['lease_token'], 'failed', [], '过期')
        store.settle(receipt.id, 'sent', relay=(22, 36))
        results = [{'messageId': 4, 'status': 'sent', 'receipt': str(receipt.id)}]
        assert repo.checkpoint(new['id'], new['lease_token'], results)
        assert repo.finish(new['id'], new['lease_token'], 'finished', results, None)

    with database() as conn:
        assert PgTelegramJobs(conn).get(old['id'])['results'] == results
        assert PgIntakeStore(conn).receipt(key).relay == (22, 36)


def test_confirmed_deliveries_enqueue_once_and_original_checkpoints_survive_expired_lease(database):
    with database() as conn:
        intake, jobs = PgIntakeStore(conn), PgOriginalJobs(conn)
        media = Media('video')
        ref = SourceRef(24, 6)
        collected = intake.register(NewAsset('source', media, ref=ref), 'forward', forward_key(ref))
        assert jobs.get(collected.asset.id) is None
        intake.settle(collected.receipt.id, 'sent', relay=(22, 81))
        assert jobs.get(collected.asset.id)['state'] == 'queued'
        assert jobs.claim(22, []) is None
        assert jobs.claim(23, [24]) is None
        manual = intake.observe_relay(RelayEvent(22, 82, media, carries=SourceRef(29, 8)))
        old = jobs.claim(22, [])
        assert old['asset_id'] == manual.asset.id
        assert not jobs.request(manual.asset.id)['verified']
        marker = {'size': 9, 'checksum': 'a' * 64, 'extension': '.mp4', 'relay': -1000000000022, 'message_id': 82}
        assert jobs.verify(old, marker)
        conn.execute("UPDATE telegram_original_jobs SET lease_until = now() - interval '1 second' WHERE asset_id = %s",
                     (manual.asset.id,))
        new = jobs.claim(22, [])
        assert new['asset_id'] == old['asset_id'] and new['lease_token'] != old['lease_token']
        assert new['verified'] == marker and not jobs.finish(old, 'ready')
        assert jobs.finish(new, 'ready')
        intake.observe_relay(RelayEvent(22, 82, media, carries=SourceRef(29, 8)))
        assert jobs.get(manual.asset.id)['state'] == 'ready'
        assert jobs.request(manual.asset.id) == {'state': 'queued', 'verified': marker, 'error': None}


@pytest.mark.asyncio
async def test_album_overlapping_batches_reverse_arrival_and_restart_preserve_order_and_receipts(database):
    source = Source('s', 'channel', '来源', 24, 'user:7')
    group = -12345
    relay = -1000000000022
    messages = {i: video(i, group=group) for i in (7, 10, 12, 15)}
    sent = []

    async def forward(peer, ids, from_peer):
        sent.extend(ids)
        return [SimpleNamespace(id=i + 1000) for i in ids]

    # 模拟升级前第一批已存位置 1，但它实际排在后来导入的较早成员之后。
    with database() as conn:
        store = PgIntakeStore(conn)
        ref = SourceRef(24, 12)
        previous = store.register(NewAsset('source', Media('video'), ref=ref, album=Album(group, 1)),
                                  'forward', forward_key(ref))
        store.settle(previous.receipt.id, 'sent', relay=(22, 1012))

    for ids in ([15], [7, 15, 7], [15, 12, 10], [15, 12, 10, 7]):
        tg = SimpleNamespace(get_entity=AsyncMock(return_value='来源'), get_input_entity=AsyncMock(return_value='中转'),
                             get_messages=AsyncMock(return_value=[messages[i] for i in set(ids)]), forward_messages=forward)
        with database() as conn:
            result = await collect_job(PgIntakeStore(conn), tg, relay, {'source': asdict(source), 'ids': ids})
            assert {item['status'] for item in result} == {'sent'}

    assert sent == [15, 7, 10]
    with database() as conn:
        store = PgIntakeStore(conn)
        members = store.album(24, group)
        assert [(a.ref.message_id, a.album.index) for a in members] == [(7, 1), (10, 2), (12, 3), (15, 4)]
        assert members[2].id == previous.asset.id
        assert store.asset(previous.asset.id).album.index == 3
        first = store.list_assets(AssetQuery(limit=2))
        second = store.list_assets(AssetQuery(limit=2, cursor=first.next))
        assert [item.asset.ref.message_id for item in first.items + second.items] == [7, 10, 12, 15]
        assert [item.delivery.relay for item in first.items + second.items] == [(22, 1007), (22, 1010), (22, 1012), (22, 1015)]
        assert conn.execute('SELECT count(*) AS n FROM intake_receipts').fetchone()['n'] == 4


def test_inbox_restart_retries_unstarted_events_and_reconciles_interrupted_delivery(database):
    relay = -1000000000022
    media = asdict(Media('video', caption='原文'))
    payload = {'media': media, 'relay': relay, 'protected': False, 'origin': None}
    marker = 'wvbbot' + '1' * 32
    with database() as conn:
        inbox = PgInbox(conn)
        inbox.bot_progress(7, opening=True)
        inbox.receive('dm', 7, 110, 55, payload, document_id=100, media_ref=b'fixture')
        inbox.receive('dm', 7, 110, 56, payload, document_id=101, media_ref=b'fixture')
        inbox.receive('relay', 0, relay, 89, {'media': media, 'origin': None})
        assert inbox.relay_progress(relay)['last_message_id'] == 0

    with database() as conn:
        inbox = PgInbox(conn)
        first, second = inbox.ready('dm', 7)
        assert first['media_ref'] == b'fixture'
        first_id = inbox.prepare_dm(first, marker)
        assert first_id
        second_id = inbox.prepare_dm(second, 'wvbbot' + '2' * 32)
        inbox.expired_dm(second, second_id)

    with database() as conn:
        inbox = PgInbox(conn)
        inbox.bot_progress(7, opening=True)
        pending, = inbox.ready('dm', 7)
        assert inbox.prepare_dm(pending, 'wvbbot' + '3' * 32) is None
        status = inbox.recovery_status(relay)
        assert {g['state'] for g in status['privateGaps']} == {'needs_resubmit'}
        assert len(status['privateGaps']) == 2
        gap = status['privateGaps'][0]['id']
        assert inbox.acknowledge_gap(gap) and inbox.acknowledge_gap(gap)
        assert {e['state'] for e in status['privateEvents']} == {'needs_resubmit', 'needs_reconcile'}
        observation = {'media': {**media, 'caption': '原文\n' + marker}, 'origin': None, 'document_id': 100}
        inbox.relay_page(relay, [(90, observation)], 91)
        inbox.drain_relay(relay)
        inbox.relay_page(relay, [(90, observation)], 90)
        inbox.drain_relay(relay)
        receipt = inbox.store.receipt(dm_key(BotRef(7, 110, 55)))
        assert receipt.id == first_id and receipt.relay == (22, 90) and receipt.status == 'sent'
        status = inbox.recovery_status(relay)
        assert status['relay']['last_message_id'] == 91 and status['relay']['pendingEvents'] == 0
        assert [e['state'] for e in status['privateEvents']] == ['needs_resubmit']


def test_failed_job_retries_only_active_unstarted_members(database):
    source = Source('s', 'channel', '来源', 24, 'user:7')
    with database() as conn:
        jobs = PgTelegramJobs(conn)
        store = PgIntakeStore(conn)
        items = []
        for mid in (7, 8, 9, 10):
            ref = SourceRef(24, mid)
            reg = store.register(NewAsset('source', Media('video'), ref=ref), 'forward', forward_key(ref))
            if mid in (9, 10):
                store.start_delivery([reg.receipt.id], ticket=f'ticket{mid}')
            store.settle(reg.receipt.id, 'unknown')
            if mid == 8:
                conn.execute('UPDATE intake_assets SET trashed_at = now() WHERE id = %s', (reg.asset.id,))
            if mid == 10:
                store.settle(reg.receipt.id, 'sent', relay=(22, 98))
            items.append(dict(messageId=mid, receipt=str(reg.receipt.id), status='unknown'))
        job = dict(results=items, source_peer=source.peer, paused_ids=[])
        jobs.refresh_failed_results(job)
        assert [i['status'] for i in items] == ['absent', 'skipped', 'unknown', 'sent']
        claimed = store.claim(items[0]['receipt'])
        assert claimed and not claimed.attempt_started and claimed.status == 'pending'
        assert all(store.claim(i['receipt']) is None for i in items)


def test_recovery_status_explains_rejected_relay_messages(database):
    relay = -1000000000022
    reason = 'Telegram 已启用内容保护，禁止复制或保留该媒体。'
    with database() as conn:
        inbox = PgInbox(conn)
        inbox.receive('relay', 0, relay, 92, {'rejection': reason})
        row, = inbox.ready('relay', 0, chat_id=relay)
        inbox.apply_relay(row)

        status = inbox.recovery_status(relay)

    assert status['relay']['pendingEvents'] == 0
    assert status['relayIssues'] == [{'chat_id': relay, 'message_id': 92, 'state': 'done', 'error': reason}]


def test_account_route_requires_saved_session_and_expires_legacy_unrouted_job(database):
    from app.session_crypto import SessionCipher
    from app.sessions import save_session

    source = Source('s', 'channel', '来源', 24, 'user:7')
    other = Source('o', 'channel', '另一来源', 25, 'user:8')
    with database() as conn:
        jobs = PgTelegramJobs(conn)
        jobs.advertise([source.account, other.account])
        assert not jobs.claimable(source.account) and not jobs.claimable(other.account)
        save_session(conn, SessionCipher({'v1': bytes(32)}), 'user', 8, 'fixture')
        jobs.advertise([source.account, other.account])
        assert jobs.claimable(other.account) and not jobs.claimable(source.account)
        old = jobs.enqueue(source, [7])
        queued = jobs.enqueue(other, [8])
        conn.execute("UPDATE telegram_intake_jobs SET created_at = now() - interval '6 minutes' WHERE id = %s",
                     (old['id'],))
        jobs.fail_unrouted([asdict(source), asdict(other)])
        assert jobs.get(old['id'])['state'] == 'failed'
        assert jobs.claim(other.account)['id'] == queued['id']


@pytest.mark.parametrize('action', ['remove', 'cache'])
def test_cleanup_after_failed_preparation_preserves_receipt_and_checks_live_use(database, tmp_path, action):
    import hashlib
    from psycopg.types.json import Jsonb
    from app import store
    from app.assets_api import CacheDirLocator
    from app.library_cleanup import Skip, Target, _one

    auth = SimpleNamespace(sign_field_preview=lambda data: hashlib.sha256(data).hexdigest())
    cache = CacheDirLocator(tmp_path)
    work = uuid4()
    with database() as conn:
        intake = PgIntakeStore(conn)
        ref = SourceRef(24, 22)
        reg = intake.register(NewAsset('source', Media('video'), ref=ref), 'forward', forward_key(ref))
        aid = reg.asset.id
        intake.settle(reg.receipt.id, 'sent', relay=(25, 6))
        content = b'checked original'
        path = tmp_path / f'{aid}.mp4'
        path.write_bytes(content)
        evidence = dict(extension='.mp4', size=len(content), checksum=hashlib.sha256(content).hexdigest())
        conn.execute("INSERT INTO telegram_original_jobs (asset_id, state, verified) VALUES (%s,'ready',%s)",
                     (aid, Jsonb(evidence)))
        conn.execute("INSERT INTO drafts (id,slot,version,title,permission) VALUES (%s,%s,1,'测试作品','公开')",
                     (work, f'single:{aid}'))
        conn.execute("INSERT INTO episodes (id,draft_id,asset_id,title,position) VALUES (%s,%s,%s,'测试',0)",
                     (uuid4(), work, str(aid)))
        if action == 'remove':
            preview = _one(conn, auth, cache, Target(id=aid), action, False)
            assert preview['status'] == 'ready' and '草稿' in preview.get('warning', '')
        else:
            with pytest.raises(Skip, match='草稿'):
                _one(conn, auth, cache, Target(id=aid), action, False)
        conn.execute("""INSERT INTO publish_preparations
                     (work_id,version,site,make_public,defaults_revision,service_revision,state)
                     VALUES (%s,1,'test',false,0,0,'failed')""", (work,))
        assert store.list_drafts(conn) == []
        queue = 'SELECT d.slot ' + store.CURRENT_PREPARATIONS + ' AND p.site=%s ORDER BY p.due DESC'
        assert conn.execute(queue, ('test',)).fetchone()
        preview = _one(conn, auth, cache, Target(id=aid), action, False)
        assert preview['status'] == 'ready' and preview['bytes'] == len(content)
        assert bool(preview.get('warning')) == (action == 'remove')
        target = Target(id=aid, proof=preview['proof'])
        conn.execute("UPDATE publish_preparations SET state='active' WHERE work_id=%s", (work,))
        with pytest.raises(Skip, match='发布任务'):
            _one(conn, auth, cache, target, action, True)
        assert path.exists() and not intake.asset(aid).trashed
        conn.execute("UPDATE publish_preparations SET state='failed' WHERE work_id=%s", (work,))
        result = _one(conn, auth, cache, target, action, True)
        assert result['status'] == 'success' and not path.exists()
        assert intake.asset(aid).trashed == (action == 'remove')
        assert bool(conn.execute(queue, ('test',)).fetchone()) == (action == 'cache')
        assert intake.receipt(forward_key(ref)).relay == (25, 6)
        assert PgOriginalJobs(conn).get(aid)['state'] == 'missing'
        assert conn.execute('SELECT state FROM publish_preparations WHERE work_id=%s', (work,)).fetchone()['state'] == 'failed'
