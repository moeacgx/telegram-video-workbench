from dataclasses import asdict
from uuid import uuid4

from psycopg.types.json import Jsonb

from ..asset_titles import COPY_PREFIX, PgAssetTitles, TitleWorkflow
from ..intake import BotRef, IntakeConflict, IntakeService, Media, NewAsset, PgIntakeStore, RelayEvent, Sent, SourceRef, dm_key, raw_chat_id
from .protection import inbox_rejection, media_rejection
from .source_copies import copy_identity
from .source_copies import media_identity


class PgInbox:
    def __init__(self, conn):
        self.conn = conn
        self.store = PgIntakeStore(conn)

    def receive(self, kind, bot_id, chat_id, message_id, payload, *, document_id=None, media_ref=None):
        # 重新收到同一更新时可刷新未使用的文件引用。已完成的事件保留去重键。
        # 重复更新缺少保护标志时，不能覆盖先前已记录的拒绝。
        self.conn.execute(
            'INSERT INTO telegram_intake_events (kind, bot_id, chat_id, message_id, payload, document_id, media_ref) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (kind, bot_id, chat_id, message_id) DO UPDATE '
            'SET payload = excluded.payload, document_id = excluded.document_id, media_ref = excluded.media_ref, '
            "state = 'queued', next_attempt_at = CASE WHEN telegram_intake_events.state = 'needs_resubmit' "
            'THEN clock_timestamp() ELSE telegram_intake_events.next_attempt_at END, '
            "error = CASE WHEN telegram_intake_events.state = 'needs_resubmit' THEN NULL ELSE telegram_intake_events.error END "
            "WHERE (excluded.payload ? 'rejection' OR (NOT (telegram_intake_events.payload ? 'rejection') "
            "AND telegram_intake_events.payload->>'protected' IS DISTINCT FROM 'true')) AND "
            "((excluded.kind = 'dm' AND telegram_intake_events.state IN ('queued', 'needs_resubmit')) "
            "OR (excluded.kind = 'relay' AND telegram_intake_events.state = 'queued' "
            "AND (excluded.payload ? 'rejection' OR excluded.payload->>'own_bot_id' IS NOT NULL)))",
            (kind, bot_id, chat_id, message_id, Jsonb(payload), document_id, media_ref))

    def ready(self, kind, bot_id, *, chat_id=None):
        return self.conn.execute(
            "SELECT * FROM telegram_intake_events WHERE kind = %s AND bot_id = %s AND state = 'queued' "
            'AND next_attempt_at <= clock_timestamp() AND (%s::bigint IS NULL OR chat_id = %s) '
            'ORDER BY next_attempt_at, message_id LIMIT 25', (kind, bot_id, chat_id, chat_id)).fetchall()

    def finish(self, row, state, error=None, *, marker_cleanup=None):
        if state == 'done' and marker_cleanup:
            self.conn.execute(
                'UPDATE telegram_intake_events SET state = %s, error = %s, '
                "next_attempt_at = clock_timestamp() + interval '30 seconds', "
                'media_ref = NULL, '
                "payload = payload || jsonb_build_object('marker_cleanup', %s::text) "
                "WHERE kind = %s AND bot_id = %s AND chat_id = %s AND message_id = %s AND state <> 'done'",
                (state, error, marker_cleanup, row['kind'], row['bot_id'], row['chat_id'], row['message_id']))
            return
        self.conn.execute(
            'UPDATE telegram_intake_events SET state = %s, error = %s, '
            "next_attempt_at = clock_timestamp() + interval '30 seconds', "
            "media_ref = CASE WHEN %s = 'queued' THEN media_ref ELSE NULL END "
            "WHERE kind = %s AND bot_id = %s AND chat_id = %s AND message_id = %s AND state <> 'done'",
            (state, error, state, row['kind'], row['bot_id'], row['chat_id'], row['message_id']))

    def pending_marker_cleanups(self, chat_id, limit=25):
        return self.conn.execute(
            "SELECT message_id, payload->>'marker_cleanup' AS marker "
            'FROM telegram_intake_events '
            "WHERE kind = 'relay' AND bot_id = 0 AND chat_id = %s AND state = 'done' "
            "AND payload ? 'marker_cleanup' AND next_attempt_at <= clock_timestamp() "
            'ORDER BY next_attempt_at, message_id LIMIT %s',
            (chat_id, limit)).fetchall()

    def clear_marker_cleanup(self, chat_id, message_id):
        self.conn.execute(
            "UPDATE telegram_intake_events SET payload = payload - 'marker_cleanup' "
            "WHERE kind = 'relay' AND bot_id = 0 AND chat_id = %s AND message_id = %s",
            (chat_id, message_id))

    def defer_marker_cleanup(self, chat_id, message_id, seconds=60):
        self.conn.execute(
            "UPDATE telegram_intake_events SET next_attempt_at = clock_timestamp() + make_interval(secs => %s) "
            "WHERE kind = 'relay' AND bot_id = 0 AND chat_id = %s AND message_id = %s "
            "AND payload ? 'marker_cleanup'",
            (seconds, chat_id, message_id))

    def bot_progress(self, bot_id, *, opening=False):
        with self.conn.transaction():
            self.conn.execute(
                'INSERT INTO telegram_bot_private_gaps (id, bot_id, possible_from, through_at) '
                'SELECT %s, %s, p.last_seen_at, clock_timestamp() FROM (SELECT 1) anchor '
                'LEFT JOIN telegram_bot_progress p ON p.bot_id = %s '
                "WHERE %s OR p.last_seen_at < clock_timestamp() - interval '30 seconds'",
                (uuid4(), bot_id, bot_id, opening))
            self.conn.execute(
                'INSERT INTO telegram_bot_progress (bot_id, last_seen_at) VALUES (%s, clock_timestamp()) '
                'ON CONFLICT (bot_id) DO UPDATE SET last_seen_at = excluded.last_seen_at', (bot_id,))

    def relay_progress(self, chat_id):
        self.conn.execute('INSERT INTO telegram_relay_progress (chat_id) VALUES (%s) ON CONFLICT DO NOTHING', (chat_id,))
        return self.conn.execute('SELECT * FROM telegram_relay_progress WHERE chat_id = %s', (chat_id,)).fetchone()

    def relay_retry(self, chat_id, seconds, error=None):
        self.conn.execute(
            'UPDATE telegram_relay_progress SET error = %s, '
            'next_check_at = clock_timestamp() + make_interval(secs => %s) WHERE chat_id = %s',
            (error, seconds, chat_id))

    def request_relay_check(self, chat_id):
        self.relay_progress(chat_id)
        return self.conn.execute(
            'UPDATE telegram_relay_progress SET next_check_at = clock_timestamp() WHERE chat_id = %s '
            'RETURNING chat_id, last_message_id, checked_at, next_check_at, error', (chat_id,)).fetchone()

    def relay_due(self, chat_id):
        self.relay_progress(chat_id)
        return self.conn.execute(
            'SELECT last_message_id FROM telegram_relay_progress '
            'WHERE chat_id = %s AND next_check_at <= clock_timestamp()', (chat_id,)).fetchone()

    def drain_relay(self, chat_id):
        for row in self.ready('relay', 0, chat_id=chat_id):
            try:
                self.apply_relay(row)
            except IntakeConflict:
                self.finish(row, 'queued', '等待核对中转消息与已有投递回执。')

    def relay_page(self, chat_id, messages, last_id):
        # 游标只随授权历史扫描前进。实时通知可能乱序，不能证明较早区间已读完。
        with self.conn.transaction():
            for message_id, payload in messages:
                self.receive('relay', 0, chat_id, message_id, payload)
            self.conn.execute(
                'UPDATE telegram_relay_progress SET last_message_id = greatest(last_message_id, %s), '
                'checked_at = clock_timestamp(), error = NULL WHERE chat_id = %s', (last_id, chat_id))

    def recovery_status(self, relay):
        progress = self.relay_progress(relay)
        gaps = self.conn.execute(
            "SELECT id, possible_from, through_at, 'needs_resubmit' AS state FROM telegram_bot_private_gaps "
            'WHERE acknowledged_at IS NULL ORDER BY through_at LIMIT 100').fetchall()
        events = self.conn.execute(
            "SELECT bot_id, chat_id, message_id, state, error FROM telegram_intake_events WHERE kind = 'dm' "
            "AND (state IN ('needs_resubmit', 'needs_reconcile') OR (state = 'queued' AND error IS NOT NULL)) "
            'ORDER BY next_attempt_at DESC LIMIT 100').fetchall()
        legacy = self.conn.execute(
            "SELECT r.dedupe_key, 'needs_reconcile' AS state, r.error FROM intake_receipts r "
            "WHERE r.lane = 'dm' AND r.status IN ('pending', 'unknown') AND r.attempt_started "
            "AND NOT EXISTS (SELECT 1 FROM telegram_intake_events e WHERE e.kind = 'dm' AND "
            "r.dedupe_key = concat_ws(':', 'bot', e.bot_id, e.chat_id, e.message_id)) "
            'ORDER BY r.updated_at DESC LIMIT 100').fetchall()
        pending = self.conn.execute(
            "SELECT count(*) AS n FROM telegram_intake_events WHERE kind = 'relay' AND chat_id = %s AND state = 'queued'",
            (relay,)).fetchone()['n']
        relay_events = self.conn.execute(
            "SELECT chat_id, message_id, state, error FROM telegram_intake_events "
            "WHERE kind = 'relay' AND chat_id = %s AND error IS NOT NULL "
            'ORDER BY message_id DESC LIMIT 100', (relay,)).fetchall()
        return {'relay': {**progress, 'pendingEvents': pending}, 'relayIssues': relay_events,
                'privateGaps': gaps, 'privateEvents': events, 'legacyPrivateReceipts': legacy}

    def acknowledge_gap(self, gap_id):
        return self.conn.execute(
            'UPDATE telegram_bot_private_gaps SET acknowledged_at = coalesce(acknowledged_at, clock_timestamp()) '
            'WHERE id = %s', (gap_id,)).rowcount == 1

    def prepare_dm(self, row, marker, *, rejection=None):
        payload = row['payload']
        rejection = rejection or inbox_rejection(payload)
        if rejection and 'media' not in payload:
            self.finish(row, 'done', rejection)
            return None
        ref = BotRef(row['bot_id'], row['chat_id'], row['message_id'])
        key = dm_key(ref)
        with self.conn.transaction():
            origin = SourceRef(**payload['origin']) if not rejection and payload['origin'] else None
            media = Media(payload['media']['kind']) if rejection else Media(**payload['media'])
            registered = self.store.register(NewAsset('bot_dm', media, ref=origin, bot=ref),
                                             'dm', key, reuse_delivered=True)
            receipt = registered.receipt
            if registered.asset.trashed or receipt.key != key or receipt.status not in ('pending', 'unknown', 'absent'):
                self.finish(row, 'done', rejection or receipt.error)
                return None
            if receipt.status == 'unknown' or (receipt.status == 'pending' and receipt.attempt_started):
                if receipt.status == 'pending':
                    self.store.settle(receipt.id, 'unknown', error='Bot 复制回执未确认，等待中转核对。')
                self.finish(row, 'needs_reconcile', f'{rejection} 等待中转核对。' if rejection else '等待中转核对。')
                return None
            if receipt.status == 'absent' and self.store.claim(receipt.id) is None:
                other = self.store.other_delivery(receipt.asset_id, exclude=receipt.id)
                if other is not None and other.status == 'sent':
                    self.finish(row, 'done', rejection or other.error)
                else:
                    self.finish(row, 'queued', '等待其他入口投递结果。')
                return None
            if rejection:
                self.store.settle(receipt.id, 'content_protected', error=rejection)
                self.finish(row, 'done', rejection)
                return None
            return receipt.id if self.store.start_delivery([receipt.id], ticket=marker) else None

    def settle_dm(self, row, receipt_id, sent: Sent):
        with self.conn.transaction():
            relay = (raw_chat_id(row['payload']['relay']), sent.message_id) if sent.outcome == 'sent' else None
            receipt = self.store.settle(receipt_id, sent.outcome, relay=relay, error=sent.error)
            state = 'needs_reconcile' if receipt.status == 'unknown' else 'done'
            self.finish(row, state, receipt.error)

    def expired_dm(self, row, receipt_id):
        with self.conn.transaction():
            receipt = self.store.settle(receipt_id, 'absent', error='Telegram 媒体引用已过期，请重发原消息。')
            if receipt.status == 'sent':
                self.finish(row, 'done')
            else:
                self.finish(row, 'needs_resubmit', receipt.error)

    def retry_dm(self, row, receipt_id, delay):
        with self.conn.transaction():
            receipt = self.store.settle(receipt_id, 'absent', error=f'Telegram 限流，等待 {delay} 秒。')
            if receipt.status == 'sent':
                self.finish(row, 'done')
                return
            self.conn.execute(
                'UPDATE telegram_intake_events SET error = %s, '
                'next_attempt_at = clock_timestamp() + make_interval(secs => %s) '
                "WHERE kind = 'dm' AND bot_id = %s AND chat_id = %s AND message_id = %s",
                (receipt.error, delay, row['bot_id'], row['chat_id'], row['message_id']))

    @staticmethod
    def _relay_cleanup_marker(data, receipt):
        if not receipt or receipt.status != 'sent' or inbox_rejection(data):
            return None
        if receipt.lane not in ('forward', 'resend', 'dm') or not receipt.ticket:
            return None
        caption = (data.get('media') or {}).get('caption') or ''
        line = caption.splitlines()[-1:]
        if not line or len(line[0]) > 200 or not line[0].startswith(('wvbbot', 'wvbsource')):
            return None
        marker = line[0]
        if receipt.ticket != marker:
            return None
        return marker

    def apply_relay(self, row):
        with self.conn.transaction():
            # 在线 Bot 与授权历史读取进程可同时发现同一条中转消息。
            state = self.conn.execute(
                "SELECT state, payload FROM telegram_intake_events WHERE kind = 'relay' AND bot_id = 0 "
                'AND chat_id = %s AND message_id = %s FOR UPDATE', (row['chat_id'], row['message_id'])).fetchone()
            if state['state'] != 'queued':
                return
            data = state['payload']
            receipt = self.observe(row['chat_id'], row['message_id'], data)
            marker = self._relay_cleanup_marker(data, receipt)
            self.finish(row, 'done', inbox_rejection(data), marker_cleanup=marker)

    def observe(self, chat_id, message_id, data):
        if inbox_rejection(data):
            return None
        relay = raw_chat_id(chat_id)
        existing = self.store.receipt_for_relay(relay, message_id)
        if existing is not None and existing.status == 'sent':
            return existing
        caption = data['media'].get('caption') or ''
        if len(caption) == len(COPY_PREFIX) + 32 and caption.startswith(COPY_PREFIX):
            receipt = self.store.delivery_receipt_for_ticket(caption)
            if receipt:
                flow = TitleWorkflow(PgAssetTitles(self.conn), self.store)
                copy = flow.observe_copy(relay, message_id, caption, document_id=data.get('document_id'),
                                         sender_id=data.get('sender_id'), own_bot_id=data.get('own_bot_id'),
                                         broadcast_sender=data.get('post') is True and data.get('sender_id') == chat_id
                                         and data.get('forwarded') is False)
                if copy:
                    return copy
                raise IntakeConflict('标题工作副本缺少可核验的中转消息、媒体或发送者证据。')
        line = caption.splitlines()[-1:]
        if line and len(line[0]) <= 200 and line[0].startswith(('wvbbot', 'wvbsource')):
            receipt = self.store.delivery_receipt_for_ticket(line[0])
            if receipt and receipt.lane == 'forward':
                identity = copy_identity(line[0])
                asset = self.store.asset(receipt.asset_id)
                from ..intake import same_chat_identity
                valid = (identity and asset and asset.ref
                         and identity[1] == asset.ref.message_id
                         and same_chat_identity(identity[0], asset.ref.chat_id, asset.ref.account)
                         and identity[3] == data.get('document_id')
                         and data.get('forwarded') is False and not data.get('reply_to'))
                if not valid:
                    raise IntakeConflict('独立副本回执的来源、媒体或消息头证据不符。')
                if receipt.relay == (relay, message_id):
                    return receipt
                if receipt.status in ('pending', 'unknown') and receipt.attempt_started:
                    # The persisted per-attempt ticket and matching document ID bind
                    # this exact channel message to the source asset.
                    return self.store.settle(receipt.id, 'sent', relay=(relay, message_id))
                raise IntakeConflict('独立副本标记对应另一条消息或未开始的投递。')
            elif receipt and receipt.lane == 'dm':
                _, bot, chat, message = receipt.key.split(':')
                row = self.conn.execute(
                    "SELECT * FROM telegram_intake_events WHERE kind = 'dm' AND bot_id = %s "
                    'AND chat_id = %s AND message_id = %s', (int(bot), int(chat), int(message))).fetchone()
                same_document = bool(row and row['document_id'] and row['document_id'] == data.get('document_id')
                                     and row['payload'].get('relay') == chat_id)
                sender_verified = data.get('sender_id') == int(bot) or data.get('own_bot_id') == int(bot)
                if receipt.relay == (relay, message_id):
                    if row:
                        self.finish(row, 'done')
                    return receipt
                if receipt.status in ('pending', 'unknown') and (same_document or (row is None and sender_verified)):
                    receipt = self.store.settle(receipt.id, 'sent', relay=(relay, message_id))
                    if row:
                        self.finish(row, 'done')
                    return receipt
                if receipt.status in ('pending', 'unknown'):
                    raise IntakeConflict('Bot 回执标记缺少可核验的媒体或发送者证据。')
            elif receipt and receipt.relay == (relay, message_id):
                return receipt
            elif receipt and receipt.lane == 'resend' and receipt.status in ('pending', 'unknown'):
                # 用户补发走现有发送回执及用户会话查回。先为这条观察保留重试。
                raise IntakeConflict('来源补发仍在等待发送回执核对。')
        origin = SourceRef(**data['origin']) if data.get('origin') else None
        event = RelayEvent(relay, message_id, Media(**data['media']), carries=origin)
        if origin:
            return self.store.observe_relay(event, header_only=True).receipt
        return IntakeService(self.store, relay_chat_id=relay).observe_relay(event).receipt


def relay_payload(message, media, origin, *, peer=None, own_bot_id=None):
    if (media is not None or getattr(message, 'media', None)) and (rejection := media_rejection(message, peer)):
        return {'rejection': rejection}
    if media is None:
        return None
    return {'media': asdict(media), 'origin': asdict(origin) if origin else None,
            'document_id': media_identity(message), 'sender_id': message.sender_id, 'own_bot_id': own_bot_id,
             'post': bool(getattr(message, 'post', False)),
             'reply_to': bool(getattr(message, 'reply_to', None)),
            'forwarded': getattr(message, 'fwd_from', None) is not None}
