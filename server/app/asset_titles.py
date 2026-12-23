"""素材的本地标题、修订号和可恢复的 Telegram 同步记录。"""
from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from threading import RLock
from typing import Literal
from unicodedata import category
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from .intake.model import Asset, Receipt, same_chat_identity
from .intake.store import IntakeConflict

COPY_PREFIX = 'wvbtitle'
CAPTION_LIMIT = 1024
SyncState = Literal['idle', 'pending', 'running', 'needs_reconcile', 'synced']


def configured_relay() -> int | None:
    from telethon import types, utils

    try:
        from .telegram_application import get
        configured = int(get().relay)
    except ValueError:
        return None
    raw, kind = utils.resolve_id(configured)
    if raw > 0 and (configured > 0 or kind is types.PeerChannel):
        return raw
    return None


def source_title(asset: Asset) -> str:
    caption = (asset.media.caption or '').strip()
    if caption:
        line = caption.splitlines()[0].strip()
        return line[:80] + ('…' if len(line) > 80 else '')
    return asset.media.file_name or '未命名素材'


def clean_title(value: str) -> str:
    value = value.strip()
    if not value or value.splitlines() != [value] or any(category(char) in ('Cc', 'Cs') for char in value):
        raise ValueError('请输入一行有效的素材标题。')
    if len(value.encode('utf-16-le')) // 2 > CAPTION_LIMIT:
        raise ValueError('素材标题超过 Telegram 允许的说明文字长度。')
    return value


@dataclass(frozen=True)
class TitleAttempt:
    token: str
    kind: Literal['edit', 'denied', 'copy']
    revision: int
    title: str
    bot_id: int
    relay: int
    message_id: int
    document_id: int
    receipt_id: str | None = None

    @property
    def marker(self) -> str:
        return COPY_PREFIX + self.token


@dataclass(frozen=True)
class TitleState:
    title: str
    revision: int
    synced_revision: int
    state: SyncState
    queued: bool
    error: str | None = None
    attempt: TitleAttempt | None = None

    def public(self) -> dict:
        return {'title': self.title, 'revision': self.revision, 'syncedRevision': self.synced_revision,
                'syncState': 'pending' if self.state == 'running' else self.state,
                'queued': self.queued or self.state == 'running', 'error': self.error}


class TitleConflict(ValueError):
    def __init__(self, current: TitleState | None):
        super().__init__('素材标题版本已变更，请读回最新版后再保存或恢复。')
        self.current = current


class PgAssetTitles:
    def __init__(self, conn):
        self.conn = conn

    @staticmethod
    def _state(row) -> TitleState:
        return TitleState(row['title'], row['revision'], row['synced_revision'], row['state'], row['queued'],
                          row['error'], TitleAttempt(**row['attempt']) if row['attempt'] else None)

    def get(self, asset_id: UUID) -> TitleState | None:
        return self.many([asset_id]).get(asset_id)

    def many(self, ids: list[UUID]) -> dict[UUID, TitleState]:
        if not ids:
            return {}
        rows = self.conn.execute('SELECT * FROM asset_titles WHERE asset_id = ANY(%s)', (ids,))
        return {row['asset_id']: self._state(row) for row in rows}

    def change(self, asset_id, update, *, initial=None):
        with self.conn.transaction():
            if initial is not None:
                self.conn.execute(
                    "INSERT INTO asset_titles (asset_id, title, revision, state, queued) VALUES (%s, %s, 0, 'idle', false) "
                    'ON CONFLICT (asset_id) DO NOTHING', (asset_id, initial))
            row = self.conn.execute('SELECT * FROM asset_titles WHERE asset_id = %s FOR UPDATE', (asset_id,)).fetchone()
            current = self._state(row) if row else None
            result = update(current)
            if result is not None and result != current:
                previous, values = asdict(current), asdict(result)
                changes = [(key, value) for key, value in values.items() if value != previous[key]]
                assignments = ', '.join(f'{key} = %s' for key, _ in changes)
                self.conn.execute(
                    f'UPDATE asset_titles SET {assignments}, updated_at = clock_timestamp() WHERE asset_id = %s',
                    (*[Jsonb(value) if key == 'attempt' and value is not None else value for key, value in changes],
                     asset_id))
            return result

    def ready(self, relay: int) -> list[UUID]:
        rows = self.conn.execute(
            "SELECT asset_id FROM asset_titles WHERE queued AND state IN ('pending', 'needs_reconcile') "
            "AND EXISTS (SELECT 1 FROM intake_assets a WHERE a.id=asset_titles.asset_id AND a.trashed_at IS NULL) "
            "AND (attempt IS NULL OR attempt->>'relay' = %s) "
            'ORDER BY updated_at, asset_id LIMIT 1', (str(relay),))
        return [row['asset_id'] for row in rows]

    def interrupted(self, bot_id: int, relay: int) -> list[UUID]:
        rows = self.conn.execute(
            "SELECT asset_id FROM asset_titles WHERE state = 'running' "
            "AND (attempt->>'bot_id' = %s OR attempt->>'relay' = %s)", (str(bot_id), str(relay)))
        return [row['asset_id'] for row in rows]


class MemoryAssetTitles:
    def __init__(self):
        self.lock = RLock()
        self.rows: dict[UUID, TitleState] = {}

    def get(self, asset_id):
        return self.many([asset_id]).get(asset_id)

    def many(self, ids):
        with self.lock:
            return {asset_id: self.rows[asset_id] for asset_id in ids if asset_id in self.rows}

    def change(self, asset_id, update, *, initial=None):
        with self.lock:
            current = self.rows.get(asset_id)
            if current is None and initial is not None:
                current = TitleState(initial, 0, 0, 'idle', False)
            result = update(current)
            if result is not None:
                self.rows[asset_id] = result
            return result

    def ready(self, relay):
        with self.lock:
            return [asset_id for asset_id, row in self.rows.items() if row.queued and row.state != 'running'
                    and (not row.attempt or row.attempt.relay == relay)][:1]

    def interrupted(self, bot_id, relay):
        with self.lock:
            return [asset_id for asset_id, row in self.rows.items() if row.state == 'running'
                    and (row.attempt.bot_id == bot_id or row.attempt.relay == relay)]


class TitleWorkflow:
    def __init__(self, storage, intake):
        self.storage, self.intake = storage, intake

    def save(self, asset_id: UUID, base: int, value: str) -> TitleState:
        title = clean_title(value)
        asset = self.intake.asset(asset_id)
        if asset is None or asset.trashed:
            raise LookupError('没有这条素材。')

        def update(row):
            if row.revision != base:
                raise TitleConflict(row)
            if row.title == title and row.revision:
                return row
            return replace(row, title=title, revision=base + 1, queued=True,
                           state=row.state if row.attempt else 'pending', error=row.error if row.attempt else None)

        return self.storage.change(asset_id, update, initial=source_title(asset))

    def retry(self, asset_id: UUID, base: int) -> TitleState | None:
        def update(row):
            if (row.revision if row else 0) != base:
                raise TitleConflict(row)
            return replace(row, queued=True) if row and row.state in ('pending', 'needs_reconcile') else row

        return self.storage.change(asset_id, update)

    def wait(self, asset_id, revision, error):
        self.storage.change(asset_id, lambda row: replace(row, queued=False, error=error)
                            if row and row.revision == revision and row.state == 'pending' else None)

    def begin_edit(self, asset_id, revision, bot_id, relay, message_id, document_id) -> TitleAttempt | None:
        def update(row):
            if not row or row.revision != revision or row.state != 'pending' or not row.queued:
                return None
            attempt = TitleAttempt(uuid4().hex, 'edit', row.revision, row.title, bot_id, relay, message_id, document_id)
            return replace(row, state='running', queued=False, error=None, attempt=attempt)

        changed = self.storage.change(asset_id, update)
        return changed.attempt if changed else None

    def already_synced(self, asset_id, revision):
        self.storage.change(asset_id, lambda row: replace(row, synced_revision=revision, state='synced',
                                                          queued=False, error=None)
                            if row and row.revision == revision and row.state == 'pending' and row.queued else None)

    def edit_denied(self, asset_id, attempt):
        return self._transition(asset_id, attempt, lambda row: replace(row, attempt=replace(attempt, kind='denied')))

    def begin_copy(self, asset_id, attempt) -> TitleAttempt | None:
        def update(row):
            if row.revision != attempt.revision:
                return self._pending(row, attempt, None)
            key = f'title:{attempt.relay}:{int(attempt.token, 16)}'
            receipt = self.intake.register_title_copy(asset_id, key, attempt.marker)
            return replace(row, attempt=replace(attempt, kind='copy', receipt_id=str(receipt.id)))

        changed = self._transition(asset_id, attempt, update)
        return changed.attempt if changed else None

    @staticmethod
    def _pending(row, attempt, error):
        return replace(row, state='pending', queued=row.revision > attempt.revision, error=error, attempt=None)

    def finish(self, asset_id, attempt, *, synced=False, unknown=False, error=None):
        def update(row):
            if unknown:
                return replace(row, state='needs_reconcile', queued=False, error=error)
            if not synced:
                return self._pending(row, attempt, error)
            newer = row.revision > attempt.revision
            return replace(row, synced_revision=attempt.revision, state='pending' if newer else 'synced',
                           queued=newer, error=None, attempt=None)

        return self._transition(asset_id, attempt, update)

    def copy_rejected(self, asset_id, attempt, status, error):
        def update(row):
            self.intake.settle(UUID(attempt.receipt_id), status, error=error)
            return self._pending(row, attempt, error)

        return self._transition(asset_id, attempt, update)

    def copy_unknown(self, asset_id, attempt, error):
        def update(row):
            self.intake.settle(UUID(attempt.receipt_id), 'unknown', error=error)
            return replace(row, state='needs_reconcile', queued=False, error=error)

        return self._transition(asset_id, attempt, update)

    def recover(self, bot_id, relay):
        for asset_id in self.storage.interrupted(bot_id, relay):
            row = self.storage.get(asset_id)
            if row is None or row.state != 'running':
                continue
            attempt = row.attempt
            with self.exclusive(attempt.relay, asset_id) as locked:
                if not locked:
                    continue
                if attempt.kind == 'denied':
                    self._transition(asset_id, attempt, lambda current: replace(
                        self._pending(current, attempt, None), queued=True))
                elif attempt.kind == 'copy':
                    self.copy_unknown(asset_id, attempt, 'Bot 中断，等待核对工作副本回执。')
                else:
                    self.finish(asset_id, attempt, unknown=True, error='Bot 中断，等待核对已发送的标题。')

    @contextmanager
    def exclusive(self, relay, asset_id):
        """同一个中转频道更换 Bot 时，也不能并发执行同一条素材的远端写入。"""
        if not isinstance(self.storage, PgAssetTitles):
            yield True
            return
        conn = self.storage.conn
        key = f'wvb-title:{relay}:{asset_id}'
        locked = conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked',
                              (key,)).fetchone()['locked']
        try:
            yield locked
        finally:
            if locked:
                conn.execute('SELECT pg_advisory_unlock(hashtextextended(%s, 0))', (key,))

    def _transition(self, asset_id, attempt, update):
        return self.storage.change(asset_id, lambda row: update(row) if row and row.attempt == attempt else None)

    def observe_copy(self, relay, message_id, marker, *, document_id, sender_id=None, own_bot_id=None,
                     broadcast_sender=False, receipt_from_send=False) -> Receipt | None:
        receipt = self.intake.delivery_receipt_for_ticket(marker)
        if not receipt or receipt.lane != 'titlecopy':
            return None
        if receipt.status == 'sent':
            return receipt if receipt.relay == (relay, message_id) else None
        if receipt.status not in ('pending', 'unknown'):
            return None
        settled = None

        def update(row):
            nonlocal settled
            attempt = row.attempt if row else None
            if (not attempt or attempt.kind != 'copy' or attempt.receipt_id != str(receipt.id)
                    or attempt.relay != relay or not attempt.message_id < message_id < 2**31
                    or attempt.document_id != document_id
                    or not (receipt_from_send or sender_id == attempt.bot_id or own_bot_id == attempt.bot_id
                            or broadcast_sender)):
                return None
            settled = self.intake.settle(receipt.id, 'sent', relay=(relay, message_id))
            # 复制请求只发送核对标记。实际工作副本绑定后，再处理当前最新标题。
            return replace(row, state='pending', queued=True, error=None, attempt=None)

        self.storage.change(receipt.asset_id, update)
        if settled is None:
            # 与频道监听或发送回执并发时，另一方可能刚完成同一个绑定。
            latest = self.intake.receipt(receipt.key)
            if latest and latest.relay == (relay, message_id):
                return latest
        return settled

    def target(self, asset: Asset, relay: int, *, pinned: int | None = None) -> Receipt:
        if asset.trashed:
            raise IntakeConflict('素材已移除，不再同步标题。')
        for receipt in self.intake.receipts(asset.id):
            if receipt.status != 'sent' or not receipt.relay or receipt.relay[0] != relay:
                continue
            message_id = receipt.relay[1]
            same_as_relay = bool(
                asset.ref and not asset.ref.account and asset.ref.message_id == message_id
                and same_chat_identity(asset.ref.chat_id, relay))
            if 0 < message_id < 2**31 and not same_as_relay:
                if pinned in (None, message_id):
                    return receipt
                break
        raise IntakeConflict('素材没有当前中转频道的已确认工作副本。')
