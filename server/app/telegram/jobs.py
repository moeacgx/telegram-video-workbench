from contextlib import contextmanager
from uuid import uuid4
from dataclasses import asdict

from psycopg.types.json import Jsonb

from ..media_preview.original import OriginalEvidenceConflict, merge_original_identity
from ..store import lock_media_retention
from ..topics import ORDINARY_CHAT_OFFSET

LEASE_SECONDS = 90
RECHECK_SECONDS = 60
ACCOUNT_LEASE_SECONDS = 120
WORKER_PRESENCE_SECONDS = 90

JOB_COLUMNS = 'id, source_id, account, source_peer, message_ids, state, lease_token, lease_until, results, error, source_snapshot, paused_ids, available_at'


def peer_markers(chat: int) -> list[str]:
    chat = int(chat)
    return sorted({str(chat), str(-chat), str(-(1_000_000_000_000 + chat))})


def hold_history(conn, chat, message, *, apply, account=None, chat_key=None):
    """Under the collection lock, fence old readback jobs without losing their results.

    Never split a dispatchable batch. Once one member is held, the remaining
    members of this job are lookup-only too (see collect_job).
    """
    from ..intake import raw_chat_id
    rows = conn.execute(
        "SELECT id,source_peer,source_snapshot,state,message_ids,results,paused_ids FROM telegram_intake_jobs "
        "WHERE state IN ('queued','claimed','needs_reconcile') "
        "AND source_peer::text = ANY(%s) AND NOT paused_ids @> jsonb_build_array(%s::bigint) "
        "AND message_ids @> jsonb_build_array(%s::bigint) "
        "AND (%s::text IS NULL OR account = %s) ORDER BY id FOR UPDATE NOWAIT",
        (peer_markers(chat), message, message, account, account))
    for job in rows:
        if chat_key is not None:
            from .listen import worker_chat_id
            if worker_chat_id(job.get('source_snapshot'), job['source_peer']) != chat_key:
                continue
        elif raw_chat_id(job['source_peer']) != chat:
            continue
        items = {item['messageId']: item for item in job['results']}
        if job['state'] != 'needs_reconcile' or set(items) != set(job['message_ids']):
            return False
        pending = [i for i in items.values() if i['status'] in ('unknown', 'pending')]
        if not pending or any(i['status'] == 'absent' for i in items.values()):
            return False
        evidence = conn.execute("SELECT r.id::text AS receipt,a.source_message_id FROM intake_receipts r "
                                "JOIN intake_assets a ON a.id=r.asset_id WHERE r.id=ANY(%s::uuid[]) "
                                "AND a.source_chat_id=%s AND (r.status IN ('sent','unknown') "
                                "OR (r.status='pending' AND r.attempt_started))",
                                ([i.get('receipt') for i in pending], chat))
        matches = {(r['receipt'], r['source_message_id']) for r in evidence}
        if any((item.get('receipt'), item['messageId']) not in matches for item in pending):
            return False
        if apply:
            conn.execute('UPDATE telegram_intake_jobs SET paused_ids=paused_ids || jsonb_build_array(%s::bigint) '
                         'WHERE id=%s', (message, job['id']))
    return True


def hold_history_many(conn, chat, messages, *, apply, account=None, chat_key=None):
    """Batch form of ``hold_history`` under the same collection lock."""
    from ..intake import raw_chat_id
    wanted = {int(message) for message in messages}
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT id,source_peer,source_snapshot,state,message_ids,results,paused_ids FROM telegram_intake_jobs "
        "WHERE state IN ('queued','claimed','needs_reconcile') "
        "AND source_peer::text = ANY(%s) AND (%s::text IS NULL OR account = %s) "
        "AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(message_ids) m "
        "            WHERE m::bigint = ANY(%s)) ORDER BY id FOR UPDATE NOWAIT",
        (peer_markers(chat), account, account, sorted(wanted))).fetchall()
    held = {message: True for message in wanted}
    for job in rows:
        if chat_key is not None:
            from .listen import worker_chat_id
            if worker_chat_id(job.get('source_snapshot'), job['source_peer']) != chat_key:
                continue
        elif raw_chat_id(job['source_peer']) != chat:
            continue
        paused = {int(value) for value in (job.get('paused_ids') or [])}
        affected = ({int(value) for value in (job['message_ids'] or [])} & wanted) - paused
        if not affected:
            continue
        items = {int(item['messageId']): item for item in (job.get('results') or [])
                 if isinstance(item, dict) and item.get('messageId') is not None}
        job_ids = {int(value) for value in (job['message_ids'] or [])}
        pending = [item for item in items.values() if item.get('status') in ('unknown', 'pending')]
        valid = (job['state'] == 'needs_reconcile' and set(items) == job_ids
                 and bool(pending) and not any(item.get('status') == 'absent' for item in items.values()))
        if valid:
            evidence = conn.execute(
                "SELECT r.id::text AS receipt,a.source_message_id FROM intake_receipts r "
                "JOIN intake_assets a ON a.id=r.asset_id WHERE r.id=ANY(%s::uuid[]) "
                "AND a.source_chat_id=%s AND (r.status IN ('sent','unknown') "
                "OR (r.status='pending' AND r.attempt_started))",
                ([item.get('receipt') for item in pending], chat)).fetchall()
            matches = {(row['receipt'], int(row['source_message_id'])) for row in evidence}
            valid = all((item.get('receipt'), int(item['messageId'])) in matches for item in pending)
        if not valid:
            for message in affected:
                held[message] = False
            continue
        if apply:
            conn.execute(
                'UPDATE telegram_intake_jobs SET paused_ids=paused_ids || %s::jsonb WHERE id=%s',
                (Jsonb(sorted(affected)), job['id']))
    return held


def busy_message_info(conn, chat, ids=None, account=None, exclude_job=None):
    """Return (busy messages, messages held by queued/claimed manual jobs)."""
    from .listen import raw_lock_chat, worker_chat_id
    wanted = None if ids is None else {int(i) for i in ids}
    if wanted == set():
        return set(), set()
    raw = raw_lock_chat(chat)
    sql = (
        "SELECT id, state, source_peer, message_ids, paused_ids, source_snapshot, "
        "CASE WHEN state = 'needs_reconcile' THEN results ELSE '[]'::jsonb END AS results "
        "FROM telegram_intake_jobs "
        "WHERE state IN ('queued','claimed','needs_reconcile') "
        "AND source_peer::text = ANY(%s) AND (%s::text IS NULL OR account = %s)"
    )
    params = [peer_markers(raw), account, account]
    if wanted is not None:
        sql += (" AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(message_ids) m "
                "WHERE m::bigint = ANY(%s))")
        params.append(sorted(wanted))
    rows = conn.execute(sql, tuple(params)).fetchall()
    busy = set()
    manual_active = set()
    for job in rows:
        if exclude_job is not None and job.get('id') is not None and str(job['id']) == str(exclude_job):
            continue
        if worker_chat_id(job.get('source_snapshot'), job['source_peer']) != chat:
            continue
        message_ids = {int(i) for i in (job['message_ids'] or [])}
        if wanted is not None:
            message_ids &= wanted
        if not message_ids:
            continue
        paused = {int(i) for i in (job['paused_ids'] or [])}
        blocked = message_ids - paused
        if not blocked:
            continue
        results = job.get('results') or []
        busy_messages = blocked
        if job['state'] != 'claimed':
            unresolved = {
                int(item.get('messageId') or 0) for item in results
                if item.get('status') in ('unknown', 'pending')
                and int(item.get('messageId') or 0) not in paused
            }
            if paused and not unresolved:
                continue
            blocked_job = bool(paused) or any(item.get('status') == 'missing_media' for item in results)
            if job['state'] == 'needs_reconcile' and blocked_job:
                busy_messages = blocked & unresolved
                if not busy_messages:
                    continue
        busy |= busy_messages
        auto = bool((job.get('source_snapshot') or {}).get('auto_listen'))
        if not auto and job['state'] in ('queued', 'claimed', 'needs_reconcile'):
            manual_active |= busy_messages
    return busy, manual_active


def busy_message_ids(conn, chat, ids=None):
    return busy_message_info(conn, chat, ids)[0]


def record_worker_presence(conn, role):
    conn.execute('INSERT INTO telegram_worker_presence (role, seen_at) VALUES (%s, clock_timestamp()) '
                 'ON CONFLICT (role) DO UPDATE SET seen_at = clock_timestamp()', (role,))


def worker_presence(conn, accounts):
    workers = {row['role']: row for row in conn.execute(
        'SELECT role, seen_at, seen_at > clock_timestamp() - make_interval(secs => %s) AS online '
        'FROM telegram_worker_presence', (WORKER_PRESENCE_SECONDS,))}
    claimable = {row['account'] for row in conn.execute(
        'SELECT a.account FROM telegram_agent_accounts a JOIN account_sessions s ON s.account_key = a.account '
        'WHERE a.account = ANY(%s) AND a.claimable_until > clock_timestamp()', (accounts,))}
    return workers, claimable


def renew_claimable(conn, accounts):
    conn.execute(
        'INSERT INTO telegram_agent_accounts (account, claimable_until) '
        'SELECT account_key, clock_timestamp() + make_interval(secs => %s) '
        "FROM account_sessions WHERE kind = 'user' AND account_key = ANY(%s) "
        'ON CONFLICT (account) DO UPDATE SET claimable_until = excluded.claimable_until',
        (ACCOUNT_LEASE_SECONDS, accounts))


def lock_collection_submit(conn, chat: int) -> None:
    # Serialize job creation with the overlap check without holding a lock for
    # the duration of Telegram delivery or waiting on unrelated selections.
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                 (f'wvb-collection-submit:{int(chat)}',))


def session_lock_held_by(conn, account: str, pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    lock = 'wvb-telegram-session:' + account
    return bool(conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_locks "
        "WHERE locktype='advisory' AND granted AND pid=%s AND objsubid=1 "
        'AND classid::bigint = ((hashtextextended(%s,0) >> 32) & 4294967295::bigint) '
        'AND objid::bigint = (hashtextextended(%s,0) & 4294967295::bigint)) AS held',
        (pid, lock, lock)).fetchone()['held'])


class PgTelegramJobs:
    def __init__(self, conn):
        self.conn = conn

    def enqueue(self, source, ids, *, scope=None, recollect=None, confirmation_hash=None, auto_listen=False,
                listen_topic=None, listen_group_epoch=None, listen_topic_epoch=None, created_at=None):
        from ..intake import raw_chat_id
        from ..intake.store import collection_key
        snapshot = asdict(source)
        if scope:
            snapshot['intake_scope'] = scope
        if recollect:
            snapshot['recollect'] = recollect
        if auto_listen:
            snapshot['auto_listen'] = True
            snapshot['listen_topic'] = int(listen_topic or 0)
            snapshot['listen_group_epoch'] = int(listen_group_epoch or 0)
            snapshot['listen_topic_epoch'] = int(listen_topic_epoch or 0)
        with self.conn.transaction():
            chat = raw_chat_id(source.peer)
            self.conn.execute('SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))',
                              (collection_key(chat),))
            lock_collection_submit(self.conn, chat)
            columns = 'id, source_id, account, source_peer, message_ids, source_snapshot, confirmation_hash'
            values = [uuid4(), source.id, source.account, source.peer, Jsonb(ids), Jsonb(snapshot), confirmation_hash]
            if created_at is not None:
                columns += ', created_at'
                values.append(created_at)
            return self.conn.execute(
                f'INSERT INTO telegram_intake_jobs ({columns}) '
                f'VALUES ({", ".join(["%s"] * len(values))}) RETURNING {JOB_COLUMNS}',
                tuple(values)).fetchone()

    def advertise(self, accounts):
        with self.conn.transaction():
            selected=[account for account in sorted(accounts) if self.conn.execute(
                'SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                ('wvb-telegram-session:'+account,)).fetchone()['locked']]
            self._advertise(selected)

    def _advertise(self, accounts):
        renew_claimable(self.conn, accounts)

    def claimable(self, account):
        return self.conn.execute(
            'SELECT 1 FROM telegram_agent_accounts a JOIN account_sessions s ON s.account_key = a.account '
            'WHERE a.account = %s AND a.claimable_until > clock_timestamp()', (account,)).fetchone() is not None

    def fail_unrouted(self, configured, *, job_id=None, cleanup=None, skip_auto=False,
                      fixed_accounts=None, registry=None):
        query = (
            "UPDATE telegram_intake_jobs j SET state = 'failed', lease_token = NULL, lease_until = NULL, "
            "error = '来源已变更，或没有可领取的 Telegram 账号。请检查登录及 Agent 后重新采集。' "
            "WHERE j.state IN ('queued', 'claimed', 'needs_reconcile') "
            'AND (%s::uuid IS NULL OR j.id = %s) '
            "AND (j.lease_until IS NULL OR j.lease_until <= clock_timestamp()) "
            "AND (NOT EXISTS (SELECT 1 FROM jsonb_to_recordset(%s::jsonb) AS s(id text, account text, peer bigint) "
            'WHERE s.id = j.source_id AND s.account = j.account AND s.peer = j.source_peer) OR ('
            "j.created_at < clock_timestamp() - interval '5 minutes' AND NOT EXISTS ("
            'SELECT 1 FROM telegram_agent_accounts a JOIN account_sessions s ON s.account_key = a.account '
            'WHERE a.account = j.account AND a.claimable_until > clock_timestamp()))) '
        )
        if skip_auto:
            query += "AND COALESCE(j.source_snapshot->>'auto_listen', 'false') <> 'true' "
        query += ('RETURNING id, source_id, account, source_peer, message_ids, source_snapshot, '
                  'results, paused_ids, available_at')
        abandoned = []
        with self.conn.transaction():
            failed = self.conn.execute(query, (job_id, job_id, Jsonb(configured))).fetchall()
            from .listen import worker_chat_id
            for job in sorted(failed, key=lambda row: worker_chat_id(
                    row.get('source_snapshot'), row['source_peer'])):
                if self._defer_auto_job(job, fixed_accounts):
                    continue
                snapshot = job.get('source_snapshot') or {}
                # Only automatic listen jobs are settled from receipts here.
                # Manual jobs (including recollect generations) must keep their
                # own per-message results untouched.
                if snapshot.get('auto_listen') and snapshot.get('peer') is not None:
                    self.conn.execute(
                        "UPDATE telegram_intake_jobs SET source_snapshot = "
                        "COALESCE(source_snapshot, '{}'::jsonb) || '{\"auto_cleanup\": true}'::jsonb "
                        "WHERE id=%s", (job['id'],))
                    if cleanup is not None:
                        abandoned.append(job)
                elif not snapshot.get('auto_listen'):
                    self.refresh_failed_results(job, recover_missing=True)
                    if job.get('results'):
                        self.conn.execute(
                            'UPDATE telegram_intake_jobs SET results = %s::jsonb WHERE id = %s',
                            (Jsonb(job['results']), job['id']))
                        self.advance_collect_cursors(
                            job, registry=registry, fixed_accounts=fixed_accounts)
        for job in abandoned:
            results = cleanup(self.conn, job)
            if results is not None:
                self.conn.execute(
                    "UPDATE telegram_intake_jobs SET results = %s::jsonb, "
                    "source_snapshot = COALESCE(source_snapshot, '{}'::jsonb) - 'auto_cleanup' "
                    "WHERE id = %s AND state = 'failed'",
                    (Jsonb(results), job['id']))

    def cleanup_marked_auto(self, cleanup, *, limit=20):
        if cleanup is None:
            return
        with self.conn.transaction():
            rows = self.conn.execute(
                "SELECT id, source_id, account, source_peer, message_ids, results, paused_ids, source_snapshot "
                "FROM telegram_intake_jobs WHERE state = 'failed' "
                "AND source_snapshot->>'auto_cleanup' = 'true' ORDER BY created_at, id LIMIT %s "
                'FOR UPDATE SKIP LOCKED',
                (limit,)).fetchall()
            for job in rows:
                results = cleanup(self.conn, job)
                if results is None:
                    continue
                self.conn.execute(
                    "UPDATE telegram_intake_jobs SET results = %s::jsonb, "
                    "source_snapshot = COALESCE(source_snapshot, '{}'::jsonb) - 'auto_cleanup' "
                    "WHERE id = %s AND state = 'failed'",
                    (Jsonb(results), job['id']))

    def _defer_auto_job(self, job, fixed_accounts=None):
        from .listen import LISTEN_ORDINARY_OFFSET, auto_listen_current, worker_chat_id
        snapshot = job.get('source_snapshot') or {}
        if not snapshot.get('auto_listen'):
            return False
        ids = sorted({int(value) for value in (job.get('message_ids') or [])})
        if not ids:
            return False
        chat = worker_chat_id(snapshot, job['source_peer'])
        self.conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                          (f'wvb-listen-config:{chat}',))
        if not auto_listen_current(self.conn, snapshot, job['source_peer']):
            return False
        if not self.conn.execute(
                "SELECT 1 FROM account_sessions WHERE kind='user' AND account_key=%s",
                (job['account'],)).fetchone():
            return False
        if chat >= LISTEN_ORDINARY_OFFSET:
            if fixed_accounts is not None and job['source_id'] in fixed_accounts:
                if fixed_accounts[job['source_id']] != job['account']:
                    return False
            else:
                bound = self.conn.execute('SELECT account FROM console_sources WHERE peer=%s',
                                          (job['source_peer'],)).fetchone()
                if bound is not None and bound['account'] != job['account']:
                    return False
        topic = int(snapshot.get('listen_topic') or 0)
        target = topic if snapshot.get('forum') and topic > 0 else 0
        if self.conn.execute(
                "SELECT 1 FROM telegram_listen_progress p "
                'CROSS JOIN LATERAL jsonb_array_elements(p.deferred) entry '
                "WHERE p.chat_id = %s AND entry->>'job_id' = %s LIMIT 1",
                (chat, str(job['id']))).fetchone() is not None:
            return True
        self.conn.execute(
            'INSERT INTO telegram_listen_progress (chat_id, topic_id, mode) VALUES (%s, %s, %s) '
            'ON CONFLICT (chat_id, topic_id) DO NOTHING',
            (chat, target, 'inherit' if target > 0 else 'off'))
        entry = {'job_id': str(job['id']), 'source': job['source_id'], 'account': job['account'],
                 'topic': topic, 'ids': ids,
                 'group_epoch': int(snapshot.get('listen_group_epoch') or 0),
                 'topic_epoch': int(snapshot.get('listen_topic_epoch') or 0)}
        available_at = job.get('available_at')
        if available_at is not None:
            try:
                entry['not_before'] = available_at.timestamp()
            except AttributeError:
                pass
        self.conn.execute(
            'UPDATE telegram_listen_progress SET deferred = deferred || %s::jsonb, '
            'updated_at = clock_timestamp() WHERE chat_id = %s AND topic_id = %s',
            (Jsonb([entry]), chat, target))
        return True

    def get(self, job_id):
        return self.conn.execute(
            f'SELECT {JOB_COLUMNS} FROM telegram_intake_jobs WHERE id = %s', (job_id,)).fetchone()

    def get_locked(self, job_id):
        return self.conn.execute(
            f'SELECT {JOB_COLUMNS} FROM telegram_intake_jobs WHERE id = %s FOR UPDATE',
            (job_id,)).fetchone()

    def refresh_failed_results(self, job, *, recover_missing=False):
        """Expose safe retries and recover receipts missing from an interrupted checkpoint."""
        from ..intake import raw_chat_id
        from .listen import LISTEN_ORDINARY_OFFSET, blocked_message_ids, worker_chat_id
        snapshot = job.get('source_snapshot') or {}
        chat = raw_chat_id(job['source_peer'])
        job_chat = worker_chat_id(snapshot, job['source_peer'])
        ordinary = job_chat >= LISTEN_ORDINARY_OFFSET
        account = (job.get('account') or '') if ordinary else ''
        message_ids = [int(value) for value in (job.get('message_ids') or [])]
        results = list(job.get('results') or [])
        known = {int(item['messageId']): item for item in results
                 if isinstance(item, dict) and item.get('messageId') is not None}
        pending = [item for item in results
                   if item.get('status') in ('unknown', 'pending', 'skipped', 'absent')
                   and item.get('receipt') and item['messageId'] not in job.get('paused_ids', [])]
        if pending:
            copies = {int(key): int(value.get('generation') or 0)
                      for key, value in ((snapshot.get('recollect') or {}).get('copies') or {}).items()}
            blocked_pending = blocked_message_ids(
                self.conn, job_chat, chat, [int(item['messageId']) for item in pending],
                account=account, exclude_job=job.get('id'))
            records = self.conn.execute(
                "SELECT r.id::text AS receipt, r.status, r.attempt_started, r.ticket, r.relay_message_id, r.error, "
                "a.source_message_id, a.source_account, a.trashed_at, a.retired, a.generation, a.cleanup_revision "
                "FROM intake_receipts r JOIN intake_assets a ON a.id = r.asset_id "
                "WHERE r.id = ANY(%s::uuid[]) AND a.source_chat_id = %s AND a.source_account = %s "
                "AND r.lane IN ('forward','resend')",
                ([item['receipt'] for item in pending], chat, account))
            rows = {(row['receipt'], row['source_message_id']): row for row in records}
            for item in pending:
                row = rows.get((item['receipt'], item['messageId']))
                if row is None:
                    continue
                message_id = int(item['messageId'])
                if message_id in copies and int(row['generation']) != copies[message_id]:
                    continue
                active_copy = (bool(int(row['generation'])) and int(row['cleanup_revision']) == 0
                               and not row['retired'])
                reserved = active_copy and row['trashed_at'] is not None
                removed = (row['trashed_at'] or row['retired']) and not reserved
                recover_skipped = active_copy or '已开始投递' in (item.get('error') or '')
                if removed:
                    item.update(status='skipped', error='素材已移除。')
                elif row['status'] == 'sent':
                    if item.get('status') == 'skipped' and not recover_skipped:
                        continue
                    item.update(status='sent', error=None)
                elif row['status'] == 'absent':
                    if item.get('status') == 'skipped':
                        continue
                    item.update(status='absent',
                                error=row.get('error') or '未开始发送，可重新选择重试。')
                elif (row['status'] in ('pending', 'unknown') and not row['attempt_started']
                      and row['ticket'] is None and row['relay_message_id'] is None
                      and int(row['source_message_id']) not in blocked_pending):
                    if reserved:
                        item.update(status='skipped',
                                    error='重采副本未开始发送，请在采集历史重新选择并确认。')
                        continue
                    if (item.get('status') == 'skipped'
                            and '来源消息已不可用' in (item.get('error') or '')):
                        continue
                    reason = item.get('error') if item['status'] == 'skipped' else None
                    item.update(status='absent', error=reason or '未开始发送，可重新选择重试。')
                elif row['status'] in ('pending', 'unknown'):
                    if item.get('status') == 'skipped' and not recover_skipped:
                        continue
                    item.update(status=row['status'], error='正在等待中转结果。')
        missing = [message_id for message_id in message_ids if message_id not in known]
        if missing and recover_missing:
            copies = {int(key): int(value.get('generation') or 0)
                      for key, value in ((snapshot.get('recollect') or {}).get('copies') or {}).items()}
            blocked_missing = blocked_message_ids(
                self.conn, job_chat, chat, missing, account=account, exclude_job=job.get('id'))
            records = self.conn.execute(
                "SELECT a.source_message_id, a.generation, a.retired, a.trashed_at, "
                "a.cleanup_revision, r.id::text AS receipt, r.status, r.attempt_started, r.ticket, "
                "r.relay_message_id, r.error, r.updated_at "
                "FROM intake_receipts r "
                "JOIN intake_assets a ON a.id = r.asset_id "
                "CROSS JOIN (SELECT created_at FROM telegram_intake_jobs WHERE id = %s) jc "
                "WHERE a.source_chat_id = %s "
                "AND a.source_account = %s AND a.source_message_id = ANY(%s) "
                "AND (r.created_at >= jc.created_at OR r.updated_at >= jc.created_at) "
                "AND r.lane IN ('forward','resend') ORDER BY a.source_message_id, "
                "CASE r.status WHEN 'sent' THEN 0 WHEN 'pending' THEN 1 WHEN 'unknown' THEN 2 ELSE 3 END, "
                "CASE WHEN r.attempt_started THEN 0 ELSE 1 END, r.updated_at DESC",
                (job['id'], chat, account, missing)).fetchall()
            candidates = {}
            for row in records:
                message_id = int(row['source_message_id'])
                if message_id in copies:
                    if int(row['generation']) != copies[message_id]:
                        continue
                elif row['retired']:
                    continue
                candidates.setdefault(message_id, row)
            for message_id in message_ids:
                if message_id in known or message_id not in candidates:
                    continue
                row = candidates[message_id]
                status, error = row['status'], row['error']
                active_copy = (bool(int(row['generation'])) and int(row['cleanup_revision']) == 0
                               and not row['retired'])
                reserved = active_copy and row['trashed_at'] is not None
                removed = (row['trashed_at'] or row['retired']) and not reserved
                if removed:
                    status, error = 'skipped', '素材已移除。'
                elif status == 'sent':
                    error = None
                elif reserved and status in ('pending', 'unknown'):
                    status, error = 'skipped', '重采副本未开始发送，请在采集历史重新选择并确认。'
                elif (status in ('pending', 'unknown') and not row['attempt_started']
                      and row['ticket'] is None and row['relay_message_id'] is None
                      and message_id not in blocked_missing):
                    status, error = 'absent', error or '未开始发送，可重新选择重试。'
                elif status in ('pending', 'unknown'):
                    error = error or '正在等待中转结果。'
                known[message_id] = {'messageId': message_id, 'status': status,
                                     'receipt': row['receipt'], 'error': error}
            ordered = [known[message_id] for message_id in message_ids if message_id in known]
            message_set = set(message_ids)
            extras = [item for mid, item in known.items() if mid not in message_set]
            job['results'] = ordered + extras

    def advance_collect_cursors(self, job, *, registry=None, fixed_accounts=None):
        """Advance the manual collection point for receipts marked as delivered."""
        from ..intake import raw_chat_id
        from .listen import LISTEN_ORDINARY_OFFSET, ensure_listen_account, touch_collect_cursors, worker_chat_id
        results = job.get('results') or []
        sent_items = [item for item in results
                      if item.get('status') == 'sent' and item.get('receipt')]
        if not sent_items:
            return
        raw_chat = raw_chat_id(job['source_peer'])
        snapshot = job.get('source_snapshot') or {}
        listen_chat = worker_chat_id(snapshot, job['source_peer'])
        ordinary = listen_chat >= LISTEN_ORDINARY_OFFSET
        if ordinary:
            self.conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                              (f'wvb-listen-config:{listen_chat}',))
            source = registry.get(job['source_id']) if registry is not None else None
            fixed_ids = {item.id for item in registry.fixed} if registry is not None else set()
            snapshot_kind = snapshot.get('kind')
            if snapshot_kind not in ('channel', 'group'):
                snapshot_kind = ('channel' if int(job['source_peer']) <= -1_000_000_000_001
                                 else 'group')
            if registry is not None and job['source_id'] in fixed_ids:
                if source is None:
                    return
                allowed = (source.account == job['account']
                           and raw_chat_id(source.peer) == raw_chat
                           and source.kind == snapshot_kind
                           and bool(source.forum) == bool(snapshot.get('forum'))
                           and str(source.topic_id or '') == str(snapshot.get('topic_id') or ''))
            elif fixed_accounts is not None and job['source_id'] in fixed_accounts:
                allowed = fixed_accounts[job['source_id']] == job['account']
            else:
                binding = self.conn.execute(
                    'SELECT account,kind,peer,forum,topic_id FROM console_sources WHERE id=%s',
                    (job['source_id'],)).fetchone()
                if binding is not None:
                    allowed = (binding['account'] == job['account']
                               and raw_chat_id(int(binding['peer'])) == raw_chat
                               and binding['kind'] == snapshot_kind
                               and bool(binding['forum']) == bool(snapshot.get('forum'))
                               and str(binding['topic_id'] or '') == str(snapshot.get('topic_id') or ''))
                else:
                    allowed = False
            if not allowed:
                return
            ensure_listen_account(self.conn, listen_chat, job['account'])
        receipts = [str(item['receipt']) for item in sent_items]
        listen_account = job['account'] if ordinary else ''
        rows = {}
        for row in self.conn.execute(
                'SELECT r.id::text AS receipt, a.source_message_id, a.source_topic_id '
                'FROM intake_receipts r JOIN intake_assets a ON a.id=r.asset_id '
                "WHERE r.id = ANY(%s::uuid[]) AND a.source_chat_id=%s "
                "AND a.source_account=%s AND r.status='sent' AND NOT a.source_conflict",
                (receipts, raw_chat, listen_account)).fetchall():
            rows[row['receipt']] = row
        group_last = 0
        topic_last: dict[int, int] = {}
        for item in sent_items:
            row = rows.get(str(item['receipt']))
            if not row or int(row.get('source_message_id') or 0) != int(item.get('messageId') or 0):
                continue
            message_id = int(row['source_message_id'])
            topic = int(row['source_topic_id']) if row.get('source_topic_id') else 0
            group_last = max(group_last, message_id)
            if topic > 0:
                topic_last[topic] = max(topic_last.get(topic, 0), message_id)
        listen_account = job['account'] if ordinary else None
        cursor_updates = dict(topic_last)
        if group_last:
            cursor_updates[0] = group_last
        if cursor_updates:
            touch_collect_cursors(self.conn, listen_chat, cursor_updates, account=listen_account)

    def checkpoint(self, job_id, token, results):
        return self.conn.execute(
            'UPDATE telegram_intake_jobs SET results = %s '
            "WHERE id = %s AND lease_token = %s AND state = 'claimed' AND lease_until > clock_timestamp()",
            (Jsonb(results), job_id, token)).rowcount == 1

    def claim(self, account, *, session_pid=None):
        with self.conn.transaction():
            return self._claim(account, session_pid=session_pid)

    def _claim(self, account, *, session_pid=None):
        # The local account remover holds this lock until its transaction commits.
        if session_pid is None:
            if not self.conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                                     ('wvb-telegram-session:'+account,)).fetchone()['locked']:
                return None
        elif not session_lock_held_by(self.conn, account, session_pid):
            return None
        if not self.conn.execute("SELECT 1 FROM account_sessions WHERE kind='user' AND account_key=%s",(account,)).fetchone():
            return None
        # 行锁只覆盖挑选和领取。重新领取会生成新令牌，旧进程不能再更新这项任务。
        return self.conn.execute(
            "UPDATE telegram_intake_jobs SET state = 'claimed', lease_token = %s, "
            'lease_until = clock_timestamp() + make_interval(secs => %s) WHERE id = ('
            '  SELECT id FROM telegram_intake_jobs WHERE account = %s AND ('
            "    (state IN ('queued', 'needs_reconcile') AND available_at <= clock_timestamp() AND "
            "     (paused_ids='[]'::jsonb OR EXISTS (SELECT 1 FROM jsonb_array_elements(results) item "
            "      WHERE item->>'status' IN ('unknown','pending') AND NOT paused_ids @> jsonb_build_array(item->'messageId')))) OR "
            "    (state = 'claimed' AND lease_until <= clock_timestamp())) "
            '  ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED'
            f') RETURNING {JOB_COLUMNS}', (uuid4(), LEASE_SECONDS, account)).fetchone()

    def renew(self, job_id, token):
        return self.conn.execute(
            'UPDATE telegram_intake_jobs SET lease_until = clock_timestamp() + make_interval(secs => %s) '
            "WHERE id = %s AND lease_token = %s AND state = 'claimed' AND lease_until > clock_timestamp()",
            (LEASE_SECONDS, job_id, token)).rowcount == 1

    def finish(self, job_id, token, state, results, error, retry_after=RECHECK_SECONDS, *,
               defer_auto=False, fixed_accounts=None):
        with self.conn.transaction():
            updated = self.conn.execute(
                'UPDATE telegram_intake_jobs SET state = %s, results = COALESCE(%s::jsonb, results), error = %s, '
                'lease_token = NULL, lease_until = NULL, available_at = clock_timestamp() + make_interval(secs => %s) '
                "WHERE id = %s AND lease_token = %s AND state = 'claimed' AND lease_until > clock_timestamp()",
                (state, Jsonb(results) if results is not None else None, error, retry_after, job_id, token)).rowcount == 1
            if updated and defer_auto and state == 'failed':
                job = self.get(job_id)
                if job is not None and not self._defer_auto_job(job, fixed_accounts) and (
                        job.get('source_snapshot') or {}).get('auto_listen'):
                    self.conn.execute(
                        "UPDATE telegram_intake_jobs SET source_snapshot = "
                        "COALESCE(source_snapshot, '{}'::jsonb) || '{\"auto_cleanup\": true}'::jsonb "
                        "WHERE id = %s", (job_id,))
            return updated


class PgOriginalJobs:
    def __init__(self, conn):
        self.conn = conn

    def get(self, asset_id):
        return self.conn.execute('SELECT state, verified, error FROM telegram_original_jobs WHERE asset_id = %s',
                                 (asset_id,)).fetchone()

    def verification(self, asset_id):
        row = self.conn.execute('SELECT verified FROM telegram_original_jobs WHERE asset_id = %s', (asset_id,)).fetchone()
        return row['verified'] if row else None

    def frozen_identity(self, asset_id):
        asset = str(asset_id)
        version = f'intake:{asset}'
        rows = self.conn.execute('SELECT * FROM original_recovery_evidence WHERE asset_id = %s OR original_ref = %s',
                                 (asset, asset)).fetchall()
        if not rows:
            return None
        evidence = []
        for row in rows:
            original = row['original']
            receipt = {'size': row['receipt_size'], 'checksum': row['receipt_checksum'],
                       'duration_ms': row['receipt_duration_ms']}
            receipt_version = row['receipt_version']
            if (row['asset_id'] != asset or row['source_version'] != version or row['original_ref'] != asset
                    or not isinstance(original, dict)
                    or original.get('ref') != asset or original.get('version') != version
                    or receipt_version not in (None, version)
                    or (receipt_version is None and any(value is not None for value in receipt.values()))):
                raise OriginalEvidenceConflict('发布记录与素材的冻结原片定位不一致。')
            evidence.extend((original, receipt))
        return merge_original_identity(*evidence)

    @contextmanager
    def recovery_request(self, asset_id):
        with self.conn.transaction():
            lock_media_retention(self.conn, str(asset_id), wait=True)
            yield

    def request(self, asset_id):
        with self.recovery_request(asset_id):
            self.conn.execute(
                'INSERT INTO telegram_original_jobs (asset_id) SELECT id FROM intake_assets WHERE id=%s AND trashed_at IS NULL '
                "ON CONFLICT (asset_id) DO UPDATE SET state = 'queued', attempts = 0, available_at = now(), error = NULL "
                "WHERE telegram_original_jobs.state IN ('ready', 'failed', 'missing')", (asset_id,))
            return self.get(asset_id)

    def claim(self, relay, allowed_chats):
        # 下载进度由 Agent 在领取时重置，包含过期后重新领取的任务。
        return self.conn.execute(
            "UPDATE telegram_original_jobs SET state = 'claimed', lease_token = %s, "
            'downloaded_bytes = 0, downloaded_size = NULL, download_started_at = NULL, '
            'download_updated_at = NULL, download_speed_bps = NULL, '
            'lease_until = clock_timestamp() + make_interval(secs => %s), attempts = attempts + 1 WHERE asset_id = ('
            ' SELECT j.asset_id FROM telegram_original_jobs j JOIN intake_assets a ON a.id = j.asset_id '
            " WHERE ((j.state = 'queued' AND j.available_at <= clock_timestamp()) OR "
            "        (j.state = 'claimed' AND j.lease_until <= clock_timestamp())) "
            ' AND a.trashed_at IS NULL AND (a.origin <> \'source\' OR '
            f"(CASE WHEN a.source_account <> '' THEN a.source_chat_id + {int(ORDINARY_CHAT_OFFSET)} "
            'ELSE a.source_chat_id END) = ANY(%s)) '
            " AND EXISTS (SELECT 1 FROM intake_receipts r WHERE r.asset_id = j.asset_id AND r.status = 'sent' "
            '             AND r.relay_chat_id = %s) '
            ' ORDER BY j.available_at, j.asset_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED'
            ') RETURNING asset_id, lease_token, attempts, verified', (uuid4(), LEASE_SECONDS, allowed_chats, relay)).fetchone()

    def _update(self, job, changes, values):
        return self.conn.execute(
            f'UPDATE telegram_original_jobs SET {changes} WHERE asset_id = %s AND lease_token = %s '
            "AND state = 'claimed' AND lease_until > clock_timestamp()",
            (*values, job['asset_id'], job['lease_token'])).rowcount == 1

    def renew(self, job):
        return self._update(job, 'lease_until = clock_timestamp() + make_interval(secs => %s)', (LEASE_SECONDS,))

    def verify(self, job, verified):
        return self._update(job, 'verified = %s, lease_until = clock_timestamp() + make_interval(secs => %s)',
                            (Jsonb(verified), LEASE_SECONDS))

    def progress(self, job, downloaded_bytes, downloaded_size, speed_bps):
        return self._update(
            job,
            'downloaded_bytes = %s, downloaded_size = %s, '
            'download_started_at = COALESCE(download_started_at, clock_timestamp()), '
            'download_updated_at = clock_timestamp(), download_speed_bps = %s',
            (downloaded_bytes, downloaded_size, speed_bps),
        )

    def finish(self, job, state, error=None, retry_after=RECHECK_SECONDS):
        return self._update(
            job,
            'state = %s, error = %s, lease_token = NULL, lease_until = NULL, '
            'available_at = clock_timestamp() + make_interval(secs => %s), '
            'download_updated_at = clock_timestamp(), download_speed_bps = NULL, '
            'downloaded_bytes = CASE WHEN %s = \'ready\' THEN downloaded_bytes ELSE 0 END, '
            'downloaded_size = CASE WHEN %s = \'ready\' THEN downloaded_size ELSE NULL END',
            (state, error, retry_after, state, state),
        )

    def lock_asset(self, asset_id):
        # 会话锁覆盖暂存文件与最终文件，连接关闭后自动释放。
        row = self.conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked',
                                (f'wvb-telegram-original:{asset_id}',)).fetchone()
        return row['locked']

    @contextmanager
    def promotion_lock(self, asset_id):
        # 与发布固定引用、恢复请求和代理回收共用锁键。核验检查点仍独立提交，进程中断后可续办。
        key = f'wvb-media-retention:{asset_id}'
        locked = self.conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked',
                                   (key,)).fetchone()['locked']
        try:
            yield locked
        finally:
            if locked:
                self.conn.execute('SELECT pg_advisory_unlock(hashtextextended(%s, 0))', (key,))
