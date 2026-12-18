from contextlib import contextmanager
from uuid import uuid4
from dataclasses import asdict

from psycopg.types.json import Jsonb

from ..media_preview.original import OriginalEvidenceConflict, merge_original_identity
from ..store import lock_media_retention

LEASE_SECONDS = 90
RECHECK_SECONDS = 60
ACCOUNT_LEASE_SECONDS = 120
WORKER_PRESENCE_SECONDS = 90

JOB_COLUMNS = 'id, source_id, account, source_peer, message_ids, state, lease_token, lease_until, results, error, source_snapshot, paused_ids'


def hold_history(conn, chat, message, *, apply):
    """Under the collection lock, fence old readback jobs without losing their results.

    Never split a dispatchable batch. Once one member is held, the remaining
    members of this job are lookup-only too (see collect_job).
    """
    from ..intake import raw_chat_id
    rows = conn.execute("SELECT id,source_peer,state,message_ids,results,paused_ids FROM telegram_intake_jobs "
                        "WHERE state IN ('queued','claimed','needs_reconcile') "
                        "AND source_peer::text = ANY(%s) AND NOT paused_ids @> jsonb_build_array(%s::bigint) "
                        "AND message_ids @> jsonb_build_array(%s::bigint) ORDER BY id FOR UPDATE NOWAIT",
                        ([str(chat), f'-{chat}', f'-100{chat}'], message, message))
    for job in rows:
        if raw_chat_id(job['source_peer']) != chat:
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


class PgTelegramJobs:
    def __init__(self, conn):
        self.conn = conn

    def enqueue(self, source, ids, *, scope=None, recollect=None, confirmation_hash=None):
        from ..intake import raw_chat_id
        from ..intake.store import collection_key
        snapshot = asdict(source)
        if scope:
            snapshot['intake_scope'] = scope
        if recollect:
            snapshot['recollect'] = recollect
        with self.conn.transaction():
            chat = raw_chat_id(source.peer)
            keys = [collection_key(chat, message) for message in sorted(set(ids))]
            self.conn.execute('SELECT pg_advisory_xact_lock_shared(hashtextextended(k,0)) '
                              'FROM unnest(%s::text[]) AS keys(k)', (keys,))
            return self.conn.execute(
                'INSERT INTO telegram_intake_jobs (id, source_id, account, source_peer, message_ids,source_snapshot,confirmation_hash) '
                f'VALUES (%s, %s, %s, %s, %s,%s,%s) RETURNING {JOB_COLUMNS}',
                (uuid4(), source.id, source.account, source.peer, Jsonb(ids), Jsonb(snapshot), confirmation_hash)).fetchone()

    def advertise(self, accounts):
        with self.conn.transaction():
            selected=[account for account in sorted(accounts) if self.conn.execute(
                'SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                ('wvb-telegram-session:'+account,)).fetchone()['locked']]
            self._advertise(selected)

    def _advertise(self, accounts):
        self.conn.execute(
            'INSERT INTO telegram_agent_accounts (account, claimable_until) '
            'SELECT account_key, clock_timestamp() + make_interval(secs => %s) '
            "FROM account_sessions WHERE kind = 'user' AND account_key = ANY(%s) "
            'ON CONFLICT (account) DO UPDATE SET claimable_until = excluded.claimable_until',
            (ACCOUNT_LEASE_SECONDS, accounts))

    def claimable(self, account):
        return self.conn.execute(
            'SELECT 1 FROM telegram_agent_accounts a JOIN account_sessions s ON s.account_key = a.account '
            'WHERE a.account = %s AND a.claimable_until > clock_timestamp()', (account,)).fetchone() is not None

    def fail_unrouted(self, configured, *, job_id=None):
        self.conn.execute(
            "UPDATE telegram_intake_jobs j SET state = 'failed', lease_token = NULL, lease_until = NULL, "
            "error = '来源已变更，或没有可领取的 Telegram 账号。请检查登录及 Agent 后重新采集。' "
            "WHERE j.state IN ('queued', 'claimed', 'needs_reconcile') "
            'AND (%s::uuid IS NULL OR j.id = %s) '
            "AND (j.lease_until IS NULL OR j.lease_until <= clock_timestamp()) "
            "AND (NOT EXISTS (SELECT 1 FROM jsonb_to_recordset(%s::jsonb) AS s(id text, account text, peer bigint) "
            'WHERE s.id = j.source_id AND s.account = j.account AND s.peer = j.source_peer) OR ('
            "j.created_at < clock_timestamp() - interval '5 minutes' AND NOT EXISTS ("
            'SELECT 1 FROM telegram_agent_accounts a JOIN account_sessions s ON s.account_key = a.account '
            'WHERE a.account = j.account AND a.claimable_until > clock_timestamp())))', (job_id, job_id, Jsonb(configured)))

    def get(self, job_id):
        return self.conn.execute(
            f'SELECT {JOB_COLUMNS} FROM telegram_intake_jobs WHERE id = %s', (job_id,)).fetchone()

    def refresh_failed_results(self, job):
        """Expose safe retries for older tasks whose pre-send failure was recorded as unknown."""
        from ..intake import raw_chat_id
        pending = [item for item in job['results'] if item['status'] in ('unknown', 'pending', 'absent', 'skipped')
                   and item.get('receipt') and item['messageId'] not in job.get('paused_ids', [])]
        if not pending:
            return
        records = self.conn.execute(
            "SELECT r.id::text AS receipt, r.status, r.attempt_started, r.ticket, r.relay_message_id, "
            "a.source_message_id, a.trashed_at, a.retired, a.generation FROM intake_receipts r "
            "JOIN intake_assets a ON a.id = r.asset_id WHERE r.id = ANY(%s::uuid[]) "
            "AND a.source_chat_id = %s AND r.lane = 'forward'",
            ([item['receipt'] for item in pending], raw_chat_id(job['source_peer'])))
        rows = {(row['receipt'], row['source_message_id']): row for row in records}
        for item in pending:
            row = rows.get((item['receipt'], item['messageId']))
            if row is None:
                continue
            if row['trashed_at'] or row['retired']:
                item.update(status='skipped', error='素材已移除。')
            elif row['status'] == 'sent':
                item.update(status='sent', error=None)
            elif (row['status'] == 'unknown' and not row['attempt_started'] and row['ticket'] is None
                  and row['relay_message_id'] is None and not row['generation']):
                reason = item.get('error') if item['status'] == 'skipped' else None
                item.update(status='absent', error=reason or '采集时尚未发送到中转频道，可重试。')
            elif row['status'] in ('pending', 'unknown'):
                item.update(status=row['status'], error='正在等待中转结果。')

    def checkpoint(self, job_id, token, results):
        return self.conn.execute(
            'UPDATE telegram_intake_jobs SET results = %s '
            "WHERE id = %s AND lease_token = %s AND state = 'claimed' AND lease_until > clock_timestamp()",
            (Jsonb(results), job_id, token)).rowcount == 1

    def claim(self, account):
        with self.conn.transaction():
            return self._claim(account)

    def _claim(self, account):
        # The local account remover holds this lock until its transaction commits.
        if not self.conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                                 ('wvb-telegram-session:'+account,)).fetchone()['locked']:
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

    def finish(self, job_id, token, state, results, error, retry_after=RECHECK_SECONDS):
        return self.conn.execute(
            'UPDATE telegram_intake_jobs SET state = %s, results = COALESCE(%s::jsonb, results), error = %s, '
            'lease_token = NULL, lease_until = NULL, available_at = clock_timestamp() + make_interval(secs => %s) '
            "WHERE id = %s AND lease_token = %s AND state = 'claimed' AND lease_until > clock_timestamp()",
            (state, Jsonb(results) if results is not None else None, error, retry_after, job_id, token)).rowcount == 1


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
            " AND a.trashed_at IS NULL AND (a.origin <> 'source' OR a.source_chat_id = ANY(%s)) "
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
