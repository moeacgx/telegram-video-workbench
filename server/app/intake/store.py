"""收片存储：协议与 PostgreSQL 实现。

一切去重都落在数据库约束上（见 migrations/0003_intake.sql），这里只负责在一个事务里
「先找、找不到再插、插冲突再读回」，以及把中转频道观察与发送回执归并成同一条记录。
外部调用（Telegram）不在这里发生。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import psycopg

from ..topics import ORDINARY_CHAT_OFFSET
from .model import (
    Album, Asset, BotRef, Lane, Media, NewAsset, Receipt, Registered, RelayEvent, SourceRef, Status, relay_key, forward_key, resend_key,
)

OPEN: tuple[str, ...] = ('pending', 'unknown')
SEND_LANES: tuple[str, ...] = ('forward', 'resend', 'dm')


MAX_PAGE = 200
MAX_ALBUM_EXTRA = 20


@dataclass(frozen=True)
class AssetQuery:
    """素材分页查询。chats 为 None 表示不按来源筛；空元组表示筛选范围里没有来源（结果为空）。
    chats 保存含聊天类型的规范来源键（普通群使用独立偏移量）。
    topic_id 只在 chats 给定时有意义：话题 ID 只在它所属的群里唯一。"""

    chats: tuple[int, ...] | None = None
    topic_id: int | None = None
    limit: int = 60
    cursor: str | None = None
    receipts: tuple[uuid.UUID, ...] | None = None
    search: str = ''
    received_from: datetime | None = None
    received_until: datetime | None = None
    keep_albums: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.limit, int) or not 1 <= self.limit <= MAX_PAGE:
            raise ValueError(f'每页条数须在 1..{MAX_PAGE} 之间')
        if self.topic_id is not None and not self.chats:
            raise ValueError('按话题筛选必须同时指定所属的群')


@dataclass(frozen=True)
class ListedAsset:
    asset: Asset
    delivery: Receipt | None  # 有送达回执时取送达，否则取最近一条
    received_at: datetime | None


@dataclass(frozen=True)
class AssetPage:
    items: list[ListedAsset]
    next: str | None
    active_count: int = 0


class IntakeConflict(RuntimeError):
    """两份证据互相矛盾（例如同一条中转消息被两个素材认领）。不静默合并，交给人看。"""


class IntakeStore(Protocol):
    def register_copy(self, new: NewAsset, plan: dict) -> Registered: ...

    def register(self, new: NewAsset, lane: Lane, key: str, *, reuse_delivered: bool = False) -> Registered:
        """登记素材并为这次投递开一条 pending 回执。

        同一个稳定标识重复登记时，返回已有素材和已有回执，fresh=False，调用方不得再投递。
        reuse_delivered=True 时，若素材已有送达或在途（pending/unknown）的回执，直接返回那条而不开新回执，
        避免同一素材被第二个入口再投一份。
        """

    def settle(self, receipt_id: uuid.UUID, status: Status, *, relay: tuple[int, int] | None = None,
               error: str | None = None, ticket: str | None = None) -> Receipt:
        """给回执结案。已送达的回执不会被之后的失败或未知结果改写。"""

    def settle_unstarted(self, receipt_id: uuid.UUID, status: Status, *, error: str | None = None) -> Receipt | None:
        """Atomically settle a receipt only while it is confirmed never started."""

    def claim(self, receipt_id: uuid.UUID, *, generation=None, asset_id=None) -> Receipt | None:
        """原子领取确认未送达或从未开始的来源投递。"""

    def other_delivery(self, asset_id: uuid.UUID, *, exclude: uuid.UUID | None = None) -> Receipt | None:
        """Another delivered or in-flight receipt for the same asset, if any."""

    def start_delivery(self, receipt_ids: list[uuid.UUID], *, ticket: str | None = None,
                       atomic: bool = False, tickets: dict[uuid.UUID, str] | None = None) -> set[uuid.UUID]:
        """记录即将发起的外部操作。只有成功标记的回执可以发送。"""

    def observe_relay(self, event: RelayEvent) -> Registered:
        """登记中转频道里看到的一条消息，与已有发送回执在同一事务里归并。

        fresh=True 表示这条中转消息第一次被记下（新开观察回执，或归并进在途发送回执）；
        同一条中转消息再来一次时 fresh=False。
        """

    def receipt(self, key: str) -> Receipt | None: ...

    def receipts(self, asset_id: uuid.UUID) -> list[Receipt]: ...

    def register_title_copy(self, asset_id: uuid.UUID, key: str, ticket: str) -> Receipt:
        """为已存在的素材登记即将发送的独立工作副本，不重新收片。"""

    def delivery_receipt_for_ticket(self, ticket: str) -> Receipt | None: ...

    def receipt_for_relay(self, relay_chat: int, relay_message: int) -> Receipt | None: ...

    def asset(self, asset_id: uuid.UUID) -> Asset | None: ...

    def album(self, chat_id: int, group_id: int, account: str | None = None) -> list[Asset]:
        """按相册序号排好的成员，不按到达顺序。"""

    def list_assets(self, query: AssetQuery) -> AssetPage:
        """按收片时间倒序分页；同一相册的成员挨在一起并保持相册顺序。cursor 无效时抛 ValueError。"""


# ---- 行映射 ---------------------------------------------------------------------------

def asset_from_row(row: dict, bot: BotRef | None = None) -> Asset:
    ref = None
    if row['source_chat_id'] is not None:
        ref = SourceRef(row['source_chat_id'], row['source_message_id'], row['source_topic_id'],
                        account=row.get('source_account') or None)
    album = None
    if row['album_group_id'] is not None:
        position = row.get('album_position', row['album_index'])
        size = row['album_size']
        album = Album(row['album_group_id'], position, size if size is None or size >= position else None)
    media = Media(kind=row['media_kind'], file_name=row['file_name'], size_bytes=row['size_bytes'],
                  duration_ms=row['duration_ms'], caption=row['caption'])
    return Asset(id=row['id'], origin=row['origin'], media=media, ref=ref, bot=bot, album=album,
                 trashed=row.get('trashed_at') is not None, generation=row.get('generation', 0),
                 source_conflict=bool(row.get('source_conflict')))


def receipt_from_row(row: dict) -> Receipt:
    relay = None
    if row['relay_message_id'] is not None:
        relay = (row['relay_chat_id'], row['relay_message_id'])
    return Receipt(id=row['id'], asset_id=row['asset_id'], lane=row['lane'], key=row['dedupe_key'],
                   status=row['status'], relay=relay, error=row['error'], ticket=row['ticket'],
                   attempt_started=row['attempt_started'])


def check_settle(current: Receipt, status: Status, relay: tuple[int, int] | None) -> Receipt | None:
    """两种存储共用的结案规则。返回非 None 表示保持现状、不写。"""
    if status == 'sent' and relay is None:
        raise ValueError('送达回执必须带中转消息位置')
    if status != 'sent' and relay is not None:
        raise ValueError(f'{status} 不能带中转消息位置')
    if current.status == 'sent':
        if status == 'sent' and relay != current.relay:
            raise IntakeConflict(f'回执 {current.key} 已送达到 {current.relay}，又报送达到 {relay}')
        return current  # 已有送达证据：之后的失败、未知或重复送达都不改写
    if status == 'absent' and current.status not in OPEN:
        raise ValueError(f'只有待定或未知的回执可以核对为未送达，当前 {current.status}')
    return None


def _clip(text: str | None) -> str | None:
    return None if text is None else text[:500]


def album_identity(chat_id: int, account: str | None, topic_id: int | None, group_id: int) -> str:
    """相册的完整来源身份键：同号相册在不同群、话题或账号下互不混淆。"""
    return f'{chat_id}:{account or ""}:{topic_id or 0}:{group_id}'


def asset_album_key(ref: SourceRef | None, album: Album | None) -> str | None:
    """返回给前端的稳定分组键；没有来源聊天身份或相册身份时不生成。"""
    if ref is None or album is None:
        return None
    return album_identity(ref.chat_id, ref.account, ref.topic_id, album.group_id)


def _row_album_identity(row: dict) -> str | None:
    if row.get('album_group_id') is None or row.get('source_chat_id') is None:
        return None
    return album_identity(row['source_chat_id'], row.get('source_account'), row.get('source_topic_id'),
                          row['album_group_id'])


_ASSET_COLUMNS = ('id, origin, source_chat_id, source_message_id, source_account, source_topic_id, '
                  'album_group_id, album_index, album_size, media_kind, file_name, caption, size_bytes, duration_ms')
_ASSET_READ = _ASSET_COLUMNS + ', trashed_at, generation, source_conflict'
_PROJECT_ALBUM_LEGACY = ('CASE WHEN a.album_group_id IS NOT NULL THEN (SELECT 1 + count(*) FROM intake_assets member '
                         'WHERE member.source_chat_id = a.source_chat_id AND member.source_account = a.source_account '
                         'AND member.album_group_id = a.album_group_id '
                         'AND NOT member.retired AND member.source_message_id < a.source_message_id) END '
                         'AS album_position')
_PROJECT_ALBUM = ('CASE WHEN a.album_group_id IS NOT NULL THEN (SELECT 1 + count(*) FROM intake_assets member '
                  'WHERE member.source_chat_id = a.source_chat_id AND member.source_account = a.source_account '
                  'AND member.source_topic_id IS NOT DISTINCT FROM a.source_topic_id '
                  'AND member.album_group_id = a.album_group_id '
                  'AND NOT member.retired AND member.source_message_id < a.source_message_id) END AS album_position')
_RECEIPT_COLUMNS = 'id, asset_id, lane, dedupe_key, status, relay_chat_id, relay_message_id, ticket, error, attempt_started'


def collection_key(chat_id: int, message_id: int | None = None) -> str:
    # One chat-level source guard avoids one advisory lock per selected message,
    # which would exhaust PostgreSQL's limited shared-lock table on large batches.
    return f'wvb-collection-source:{chat_id}'


def delivery_key(chat_id: int) -> str:
    return f'wvb-collection-delivery:{int(chat_id)}'


class PgIntakeStore:
    """PostgreSQL 存储。连接沿用 app.db.connect 的约定：autocommit + dict_row，多语句写入显式开事务。"""

    def __init__(self, conn: psycopg.Connection, *, before_delivery=None):
        self.conn = conn
        self.before_delivery = before_delivery

    # -- 查询 --
    def asset(self, asset_id: uuid.UUID) -> Asset | None:
        row = self.conn.execute(
            f'SELECT {_ASSET_READ}, {_PROJECT_ALBUM} '
            'FROM intake_assets a WHERE id = %s', (asset_id,)).fetchone()
        return None if row is None else asset_from_row(row)

    def receipt(self, key: str) -> Receipt | None:
        row = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE dedupe_key = %s', (key,)).fetchone()
        return None if row is None else receipt_from_row(row)

    def delivery_receipt_for_ticket(self, ticket: str) -> Receipt | None:
        lanes = ['titlecopy'] if ticket.startswith('wvbtitle') else ['dm', 'resend', 'forward']
        row = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE lane = ANY(%s) AND ticket = %s',
            (lanes, ticket)).fetchone()
        return None if row is None else receipt_from_row(row)

    def receipt_for_relay(self, relay_chat: int, relay_message: int) -> Receipt | None:
        row = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts '
            'WHERE relay_chat_id = %s AND relay_message_id = %s '
            "ORDER BY (lane <> 'titlecopy') DESC, updated_at DESC LIMIT 1",
            (relay_chat, relay_message)).fetchone()
        return None if row is None else receipt_from_row(row)

    def receipts_by_keys(self, keys) -> dict[str, Receipt]:
        wanted = sorted(set(keys))
        if not wanted:
            return {}
        rows = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE dedupe_key = ANY(%s)',
            (wanted,)).fetchall()
        return {row['dedupe_key']: receipt_from_row(row) for row in rows}

    def current_deliveries(self, refs) -> dict[tuple[int, int, str], Receipt | None]:
        """Batch form of current_delivery, keeping the same per-message keys."""
        refs = list(refs)
        if not refs:
            return {}
        groups: dict[tuple[int, str], list] = {}
        for ref in refs:
            groups.setdefault((ref.chat_id, ref.account or ''), []).append(ref)
        result: dict[tuple[int, int, str], Receipt | None] = {}
        for (chat, account), members in groups.items():
            message_ids = sorted({ref.message_id for ref in members})
            rows = self.conn.execute(
                'SELECT source_message_id, generation FROM intake_assets '
                'WHERE source_chat_id=%s AND source_account=%s AND NOT retired '
                'AND source_message_id = ANY(%s)', (chat, account, message_ids)).fetchall()
            generations = {int(row['source_message_id']): int(row['generation'] or 0) for row in rows}
            candidates = {}
            for ref in members:
                generation = generations.get(ref.message_id, 0)
                if generation:
                    candidates[ref.message_id] = [resend_key(ref, generation),
                                                  forward_key(ref, generation)]
                else:
                    candidates[ref.message_id] = [resend_key(ref), forward_key(ref)]
            receipts = self.receipts_by_keys(
                key for keys in candidates.values() for key in keys)
            for ref in members:
                result[(ref.chat_id, ref.message_id, ref.account or '')] = next(
                    (receipts[key] for key in candidates[ref.message_id] if key in receipts), None)
        return result

    def current_delivery(self, ref):
        return self.current_deliveries([ref]).get((ref.chat_id, ref.message_id, ref.account or ''))

    def mark_old_bot_deliveries_unknown(self, bot_id: int) -> None:
        self.conn.execute(
            "UPDATE intake_receipts SET status = 'unknown', error = 'Bot 复制回执未确认。', updated_at = now() "
            "WHERE lane = 'dm' AND status = 'pending' AND attempt_started AND dedupe_key LIKE %s "
            "AND updated_at < clock_timestamp() - interval '2 minutes'", (f'bot:{bot_id}:%',))

    def receipts(self, asset_id: uuid.UUID) -> list[Receipt]:
        rows = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE asset_id = %s '
            "ORDER BY (lane = 'titlecopy' AND status = 'sent') DESC, created_at, dedupe_key",
            (asset_id,))
        return [receipt_from_row(r) for r in rows]

    def register_title_copy(self, asset_id: uuid.UUID, key: str, ticket: str) -> Receipt:
        row = self.conn.execute(
            'INSERT INTO intake_receipts (id, asset_id, lane, dedupe_key, status, ticket, attempt_started) '
            "VALUES (%s, %s, 'titlecopy', %s, 'pending', %s, true) "
            f'RETURNING {_RECEIPT_COLUMNS}', (uuid.uuid4(), asset_id, key, ticket)).fetchone()
        return receipt_from_row(row)

    def album(self, chat_id: int, group_id: int, account: str | None = None) -> list[Asset]:
        rows = self.conn.execute(
            f'SELECT {_ASSET_READ}, {_PROJECT_ALBUM} FROM intake_assets a '
            'WHERE source_chat_id = %s AND album_group_id = %s AND source_account = %s AND NOT retired '
            'ORDER BY source_message_id', (chat_id, group_id, account or ''))
        return [asset_from_row(r) for r in rows]

    def album_groups(self, chat_id: int, account: str | None, message_ids) -> dict[int, int]:
        wanted = sorted({int(value) for value in message_ids})
        if not wanted:
            return {}
        rows = self.conn.execute(
            'SELECT DISTINCT ON (source_message_id) source_message_id, album_group_id '
            'FROM intake_assets WHERE source_chat_id = %s AND source_account = %s '
            'AND NOT retired AND source_message_id = ANY(%s) AND album_group_id IS NOT NULL '
            'ORDER BY source_message_id, generation DESC',
            (chat_id, account or '', wanted)).fetchall()
        return {int(row['source_message_id']): int(row['album_group_id']) for row in rows}

    def list_assets(self, query: AssetQuery) -> AssetPage:
        if query.chats is not None and not query.chats:
            return AssetPage([], None)
        where, params = [], []
        if query.received_from is not None:
            where.append("a.media_kind='video' AND a.created_at >= %s AND a.created_at < %s")
            params.extend([query.received_from,query.received_until])
        if query.receipts is not None:
            where.append("EXISTS (SELECT 1 FROM intake_receipts r WHERE r.asset_id=a.id AND r.status='sent' AND r.id=ANY(%s::uuid[]))")
            params.append(list(query.receipts))
        if query.search:
            where.append("strpos(lower(concat_ws(' ',a.file_name,a.caption,(SELECT title FROM asset_titles WHERE asset_id=a.id))),lower(%s))>0")
            params.append(query.search)
        if query.chats is not None:
            where.append(
                '(CASE WHEN a.source_account <>\'\' THEN a.source_chat_id + '
                f'{int(ORDINARY_CHAT_OFFSET)} ELSE a.source_chat_id END) = ANY(%s)')
            params.append(list(query.chats))
        if query.topic_id is not None:
            where.append('a.source_topic_id = %s')
            params.append(query.topic_id)
        where.append('a.trashed_at IS NULL')
        where.append('a.submitted_at IS NULL')
        predicate = ' AND '.join(where)
        counts = self.conn.execute(
            'SELECT count(*) AS active '
            f'FROM intake_assets a WHERE {predicate}', params).fetchone()
        parsed_cursor = _parse_cursor(query.cursor) if query.cursor is not None else None
        legacy = parsed_cursor is not None and parsed_cursor[0] == '2'
        kind_expr = "CASE WHEN a.origin = 'merged' THEN 2 WHEN relay_group_id IS NOT NULL THEN 1 ELSE 0 END"
        value_expr = (
            "CASE WHEN a.origin = 'merged' THEN (extract(epoch from a.created_at) * 1000000)::bigint "
            'WHEN relay_group_id IS NOT NULL THEN -relay_group_id '
            'ELSE -(extract(epoch from album_created) * 1000000)::bigint END'
        )
        if legacy:
            album_expr = 'CASE WHEN a.album_group_id IS NULL THEN 0 ELSE a.album_group_id END'
            partition = 'a.source_chat_id, a.source_account, a.album_group_id'
        else:
            album_expr = ("CASE WHEN a.album_group_id IS NULL THEN '' ELSE "
                          "concat(a.source_chat_id, ':', a.source_account, ':', COALESCE(a.source_topic_id, 0), ':', "
                          'a.album_group_id) END')
            partition = 'a.source_chat_id, a.source_account, a.source_topic_id, a.album_group_id'
        rank_expr = (
            'CASE WHEN relay_group_id IS NOT NULL THEN -COALESCE(delivery_relay_id, relay_group_id) '
            'WHEN a.album_group_id IS NOT NULL THEN -COALESCE(a.source_message_id, 0) ELSE 0 END'
        )
        after = ''
        if parsed_cursor is not None:
            _, sort_kind, sort_value, sort_album, rank, last = parsed_cursor
            after = 'WHERE (sort_kind, sort_value, sort_album, rank, id) < (%s, %s, %s, %s, %s)'
            params += [int(sort_kind), int(sort_value), int(sort_album) if legacy else sort_album,
                       int(rank), uuid.UUID(last)]
        base_query = (
            f'SELECT a.{_ASSET_READ.replace(", ", ", a.")}, a.created_at, '
            '  delivery.relay_message_id AS delivery_relay_id, '
            '  CASE WHEN a.album_group_id IS NULL THEN delivery.relay_message_id '
            '       ELSE min(delivery.relay_message_id) OVER '
            f'            (PARTITION BY {partition}) '
            '       END AS relay_group_id, '
            '  CASE WHEN a.album_group_id IS NULL THEN a.created_at '
            '       ELSE min(a.created_at) OVER '
            f'            (PARTITION BY {partition}) '
            '       END AS album_created '
            'FROM intake_assets a '
            'LEFT JOIN LATERAL ('
            '  SELECT r.relay_message_id FROM intake_receipts r '
            "  WHERE r.asset_id = a.id AND r.status = 'sent' AND r.lane <> 'titlecopy' "
            '    AND r.relay_chat_id IS NOT NULL AND r.relay_message_id IS NOT NULL '
            '  ORDER BY r.created_at, r.updated_at, r.id LIMIT 1'
            ') delivery ON true '
            f'{"WHERE " + " AND ".join(where) if where else ""}'
        )
        sort_query = (
            f'SELECT a.*, computed.sort_kind, computed.sort_value, computed.sort_album, computed.rank '
            f'FROM ({base_query}) a CROSS JOIN LATERAL ('
            f'  SELECT {kind_expr} AS sort_kind, {value_expr} AS sort_value, '
            f'         {album_expr} AS sort_album, {rank_expr} AS rank'
            ') computed'
        )
        requested = query.limit + 1 + (MAX_ALBUM_EXTRA if query.keep_albums else 0)
        project_album = _PROJECT_ALBUM_LEGACY if legacy else _PROJECT_ALBUM
        rows = self.conn.execute(
            f'SELECT a.*, {project_album} FROM ('
            f'  SELECT * FROM ({sort_query}) page {after} '
            '  ORDER BY sort_kind DESC, sort_value DESC, sort_album DESC, rank DESC, id DESC LIMIT %s'
            ') a ORDER BY sort_kind DESC, sort_value DESC, sort_album DESC, rank DESC, id DESC',
            (*params, requested)).fetchall()
        selected = rows[:query.limit]
        if query.keep_albums and selected and len(rows) > len(selected):
            ident = _row_album_identity(selected[-1])
            if ident is not None:
                extra = 0
                while len(rows) > len(selected) and extra < MAX_ALBUM_EXTRA:
                    if _row_album_identity(rows[len(selected)]) != ident:
                        break
                    selected.append(rows[len(selected)])
                    extra += 1
        more = len(rows) > len(selected)
        rows = selected
        ids = [r['id'] for r in rows]
        best: dict[uuid.UUID, Receipt] = {}
        if ids:
            for r in self.conn.execute(
                    f'SELECT DISTINCT ON (asset_id) {_RECEIPT_COLUMNS} FROM intake_receipts WHERE asset_id = ANY(%s) '
                    "ORDER BY asset_id, (status = 'sent') DESC, (lane = 'titlecopy' AND status = 'sent') DESC, "
                    'updated_at DESC', (ids,)):
                best[r['asset_id']] = receipt_from_row(r)
        items = [ListedAsset(asset_from_row(r), best.get(r['id']), r['created_at']) for r in rows]
        nxt = None
        if more and rows:
            last = rows[-1]
            version = '2' if legacy else '3'
            nxt = f'{version}|{last["sort_kind"]}|{last["sort_value"]}|{last["sort_album"]}|{last["rank"]}|{last["id"]}'
        return AssetPage(items, nxt, counts['active'])

    # -- 写入 --
    def _by_source(self, ref: SourceRef) -> dict | None:
        row = self.conn.execute(
            f'SELECT {_ASSET_READ} FROM intake_assets WHERE source_chat_id = %s AND source_message_id = %s '
            'AND source_account = %s AND NOT retired FOR UPDATE',
            (ref.chat_id, ref.message_id, ref.account or '')).fetchone()
        if row is not None and row.get('source_conflict') and row['trashed_at'] is None:
            raise IntakeConflict('该消息的历史来源聊天类型存在冲突，请先在素材库核实并移除后再重采。')
        if row is None and ref.account:
            row = self.conn.execute(
                f'SELECT {_ASSET_READ} FROM intake_assets WHERE source_chat_id = %s AND source_message_id = %s '
                "AND source_account = 'user:0' AND NOT retired FOR UPDATE",
                (ref.chat_id, ref.message_id)).fetchone()
            if row is not None and row['trashed_at'] is None:
                raise IntakeConflict('该消息的历史来源账号归属不明确，请先在素材库核实并移除后再重采。')
        if row is None:
            row = self.conn.execute(
                f'SELECT {_ASSET_READ} FROM intake_assets '
                'WHERE (source_chat_id = %s OR %s = ANY(source_conflict_chats)) '
                'AND source_message_id = %s AND source_conflict AND NOT retired FOR UPDATE',
                (ref.chat_id, ref.chat_id, ref.message_id)).fetchone()
            if row is not None and row['trashed_at'] is None:
                raise IntakeConflict('该消息的历史来源聊天类型存在冲突，请先在素材库核实并移除后再重采。')
        return row

    def _by_bot(self, bot: BotRef) -> dict | None:
        return self.conn.execute(
            f'SELECT a.{_ASSET_READ.replace(", ", ", a.")} FROM intake_bot_messages b '
            'JOIN intake_assets a ON a.id = b.asset_id '
            'WHERE b.bot_id = %s AND b.chat_id = %s AND b.message_id = %s FOR UPDATE OF a',
            (bot.bot_id, bot.chat_id, bot.message_id)).fetchone()

    def _fill(self, row: dict, new: NewAsset) -> dict:
        """后到的证据只补空位（标题、话题、相册），不改已有身份。"""
        if row['generation'] or row['trashed_at'] is not None:
            return row
        ref, album = new.ref, new.album
        topic = ref.topic_id if ref else None
        caption = new.media.caption if not row['caption'] and new.media.caption else None
        file_name = new.media.file_name if not row['file_name'] and new.media.file_name else None
        if (caption is None and file_name is None
                and (topic is None or row['source_topic_id'] is not None)
                and (album is None or row['album_group_id'] is not None)):
            return row
        return self.conn.execute(
            'UPDATE intake_assets SET '
            '  caption = COALESCE(caption, %s), '
            '  file_name = COALESCE(file_name, %s), '
            '  source_topic_id = COALESCE(source_topic_id, %s), '
            '  album_group_id = COALESCE(album_group_id, %s), '
            '  album_index = CASE WHEN album_group_id IS NULL THEN %s ELSE album_index END, '
            '  album_size = CASE WHEN album_group_id IS NULL THEN %s ELSE album_size END '
            f'WHERE id = %s RETURNING {_ASSET_READ}',
            (caption, file_name, topic, album.group_id if album else None, album.index if album else None,
             album.size if album else None, row['id'])).fetchone()

    def _next_generation(self, ref: SourceRef) -> int:
        row = self.conn.execute(
            'SELECT max(generation) AS generation FROM intake_assets '
            'WHERE source_chat_id=%s AND source_message_id=%s AND source_account=%s',
            (ref.chat_id, ref.message_id, ref.account or '')).fetchone()
        current = row['generation'] if row is not None else None
        return int(current) + 1 if current is not None else 0

    def _insert_asset(self, new: NewAsset, generation=0, *, reserved=None) -> dict:
        if reserved is None:
            reserved = bool(generation)
        ref, album, media = new.ref, new.album, new.media
        row = self.conn.execute(
            f'INSERT INTO intake_assets ({_ASSET_COLUMNS}, generation, trashed_at) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END) '
            'ON CONFLICT DO NOTHING '
            f'RETURNING {_ASSET_READ}',
            (uuid.uuid4(), new.origin,
             ref.chat_id if ref else None, ref.message_id if ref else None, (ref.account or '') if ref else '',
             ref.topic_id if ref else None,
             album.group_id if album else None, album.index if album else None, album.size if album else None,
             media.kind, media.file_name, media.caption, media.size_bytes, media.duration_ms,
             generation, bool(reserved))).fetchone()
        if row is None and reserved:
            raise IntakeConflict('重采代次冲突，未发送。')
        if row is None:  # 并发登记了同一条来源消息
            row = self._fill(self._by_source(ref), new)
        return row

    def _link_bot(self, asset_id: uuid.UUID, bot: BotRef) -> None:
        row = self.conn.execute(
            'INSERT INTO intake_bot_messages (id, asset_id, bot_id, chat_id, message_id) VALUES (%s, %s, %s, %s, %s) '
            'ON CONFLICT (bot_id, chat_id, message_id) DO NOTHING RETURNING asset_id',
            (uuid.uuid4(), asset_id, bot.bot_id, bot.chat_id, bot.message_id)).fetchone()
        if row is None:
            owner = self._by_bot(bot)
            if owner is None or owner['id'] != asset_id:
                raise IntakeConflict(f'私聊消息 {bot} 已登记到另一个素材')

    def _find_or_insert(self, new: NewAsset) -> tuple[dict, bool]:
        row = self._by_bot(new.bot) if new.bot else None
        if row is None and new.ref is not None:
            row = self._by_source(new.ref)
        created = row is None
        if created:
            generation = self._next_generation(new.ref) if new.ref is not None else 0
            row = self._insert_asset(new, generation, reserved=False)
        else:
            row = self._fill(row, new)
        if new.bot is not None:
            self._link_bot(row['id'], new.bot)
        return row, created

    def register_copy(self, new: NewAsset, plan: dict) -> Registered:
        """Rotate only the reserved hidden version, in the leased job's transaction."""
        generation = plan['generation']
        key = forward_key(new.ref, generation)
        with self.conn.transaction():
            self.before_delivery()
            previous = self._by_source(new.ref)
            if previous and previous['generation'] == generation:
                receipt = self.receipt(key)
                if receipt and receipt.asset_id == previous['id']:
                    if (not receipt.attempt_started and (previous['source_topic_id'] != new.ref.topic_id
                            or previous['album_group_id'] != (new.album.group_id if new.album else None)
                            or previous['size_bytes'] != new.media.size_bytes)):
                        raise IntakeConflict('重领时来源话题、相册或媒体已变化，未拆组发送。')
                    return Registered(asset_from_row(previous), receipt, created=False, fresh=False)
                raise IntakeConflict('重采回执与素材代次不符。')
            if (not previous or str(previous['id']) != plan['id'] or previous['generation'] + 1 != generation
                    or not self.conn.execute(
                        'UPDATE intake_assets SET retired=true, source_account = CASE '
                        "WHEN source_conflict AND source_account = '' THEN 'conflict:' || id::text "
                        'ELSE source_account END WHERE id=%s AND NOT retired '
                        'AND trashed_at IS NOT NULL AND cleanup_revision=%s',
                                             (previous['id'], plan['revision'])).rowcount):
                raise IntakeConflict('已移除素材的版本已变化。')
            asset = asset_from_row(self._insert_asset(new, generation, reserved=True))
            receipt = self.conn.execute(
                "INSERT INTO intake_receipts(id,asset_id,lane,dedupe_key,status) VALUES (%s,%s,'forward',%s,'pending') "
                f'RETURNING {_RECEIPT_COLUMNS}', (uuid.uuid4(), asset.id, key)).fetchone()
            return Registered(asset, receipt_from_row(receipt), created=True, fresh=True)

    def _delivered(self, asset_id: uuid.UUID) -> dict | None:
        """已送达优先，其次在途。"""
        return self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE asset_id = %s AND status = ANY(%s) '
            "ORDER BY (status = 'sent') DESC, created_at LIMIT 1",
            (asset_id, ['sent', *OPEN])).fetchone()

    def other_delivery(self, asset_id: uuid.UUID, *, exclude: uuid.UUID | None = None) -> Receipt | None:
        row = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE asset_id = %s AND status = ANY(%s) '
            "AND (%s::uuid IS NULL OR id <> %s) "
            "ORDER BY (status = 'sent') DESC, CASE WHEN attempt_started THEN 0 ELSE 1 END, created_at LIMIT 1",
            (asset_id, ['sent', *OPEN], exclude, exclude)).fetchone()
        return None if row is None else receipt_from_row(row)

    def register(self, new: NewAsset, lane: Lane, key: str, *, reuse_delivered: bool = False) -> Registered:
        with self.conn.transaction():
            if new.bot is not None:
                self.conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                                  (f'intake-bot:{new.bot.bot_id}:{new.bot.chat_id}:{new.bot.message_id}',))
            if lane == 'forward' and self.before_delivery:
                self.before_delivery()
            row, created = self._find_or_insert(new)
            asset = asset_from_row(row, new.bot)
            if asset.generation and lane in ('forward', 'resend'):
                if lane == 'resend' and not asset.trashed:
                    receipt_key = resend_key(asset.ref, asset.generation)
                    receipt = self.receipt(receipt_key)
                    if receipt is not None:
                        if receipt.asset_id != asset.id:
                            raise IntakeConflict('当前代次缺少投递记录。')
                        return Registered(asset, receipt, created, fresh=False)
                    receipt = self.conn.execute(
                        'INSERT INTO intake_receipts (id, asset_id, lane, dedupe_key, status) '
                        "VALUES (%s, %s, 'resend', %s, 'pending') "
                        f'RETURNING {_RECEIPT_COLUMNS}',
                        (uuid.uuid4(), asset.id, receipt_key)).fetchone()
                    return Registered(asset, receipt_from_row(receipt), created, fresh=True)
                receipt = self.receipt(forward_key(asset.ref, asset.generation))
                if receipt is not None and receipt.asset_id == asset.id:
                    return Registered(asset, receipt, created, fresh=False)
                if lane == 'forward' and created and receipt is None:
                    receipt = self.conn.execute(
                        'INSERT INTO intake_receipts (id, asset_id, lane, dedupe_key, status) '
                        "VALUES (%s, %s, 'forward', %s, 'pending') "
                        f'RETURNING {_RECEIPT_COLUMNS}',
                        (uuid.uuid4(), asset.id, forward_key(asset.ref, asset.generation))).fetchone()
                    return Registered(asset, receipt_from_row(receipt), created, fresh=True)
                raise IntakeConflict('当前代次缺少投递记录。')
            existing = self.conn.execute(
                f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE dedupe_key = %s FOR UPDATE', (key,)).fetchone()
            if existing is not None:
                if existing['asset_id'] != asset.id:
                    raise IntakeConflict(f'回执 {key} 属于另一个素材')
                return Registered(asset, receipt_from_row(existing), created, fresh=False)
            if asset.trashed:
                previous = self.receipts(asset.id)
                if not previous:
                    raise IntakeConflict('已移除素材缺少历史回执，不重新登记。')
                return Registered(asset, previous[0], created=False, fresh=False)
            if reuse_delivered:
                delivered = self._delivered(asset.id)
                if delivered is not None:
                    return Registered(asset, receipt_from_row(delivered), created, fresh=False)
            receipt = self.conn.execute(
                'INSERT INTO intake_receipts (id, asset_id, lane, dedupe_key, status) '
                'VALUES (%s, %s, %s, %s, %s) '
                f'RETURNING {_RECEIPT_COLUMNS}',
                (uuid.uuid4(), asset.id, lane, key, 'pending')).fetchone()
            return Registered(asset, receipt_from_row(receipt), created, fresh=True)

    def _take_relay(self, receipt: Receipt, relay: tuple[int, int]) -> None:
        """同一条中转消息若已由频道观察登记，并入这条发送回执（删掉观察行）。"""
        other = self.conn.execute(
            f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE relay_chat_id = %s AND relay_message_id = %s '
            'AND id <> %s FOR UPDATE', (relay[0], relay[1], receipt.id)).fetchone()
        if other is None:
            return
        if other['asset_id'] != receipt.asset_id or other['lane'] != 'relay':
            raise IntakeConflict(f'中转消息 {relay} 已被回执 {other["dedupe_key"]} 认领')
        self.conn.execute('DELETE FROM intake_receipts WHERE id = %s', (other['id'],))

    def settle(self, receipt_id: uuid.UUID, status: Status, *, relay: tuple[int, int] | None = None,
               error: str | None = None, ticket: str | None = None) -> Receipt:
        with self.conn.transaction():
            if relay is not None:
                self._lock_relay(relay)
            row = self.conn.execute(
                f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE id = %s FOR UPDATE', (receipt_id,)).fetchone()
            if row is None:
                raise LookupError(f'回执 {receipt_id} 不存在')
            current = receipt_from_row(row)
            keep = check_settle(current, status, relay)
            if keep is not None:
                return keep
            if relay is not None:
                self._take_relay(current, relay)
                asset_meta = self.conn.execute(
                    'SELECT generation, trashed_at FROM intake_assets WHERE id=%s', (current.asset_id,)).fetchone()
                if (current.lane == 'forward' and asset_meta and asset_meta['generation']
                        and asset_meta['trashed_at'] is not None):
                    # Before the 0034 delivery trigger, in the same transaction. Once removed
                    # or reserved again, cleanup_revision is never zero on this row again.
                    if not current.attempt_started or not current.ticket:
                        raise IntakeConflict('重采缺少已启动的独立副本凭据。')
                    self.conn.execute('UPDATE intake_assets SET trashed_at=NULL WHERE id=%s AND NOT retired '
                                      'AND generation=%s AND cleanup_revision=0 AND trashed_at IS NOT NULL',
                                      (current.asset_id, int(current.key.split(':')[-2])))
            row = self.conn.execute(
                'UPDATE intake_receipts SET status = %s, relay_chat_id = %s, relay_message_id = %s, '
                "  error = %s, ticket = COALESCE(%s, ticket), "
                "  attempt_started = CASE WHEN %s = 'absent' THEN false ELSE attempt_started END, updated_at = now() "
                f'WHERE id = %s RETURNING {_RECEIPT_COLUMNS}',
                (status, relay[0] if relay else None, relay[1] if relay else None, _clip(error), ticket,
                 status, receipt_id)).fetchone()
            return receipt_from_row(row)

    def settle_unstarted(self, receipt_id: uuid.UUID, status: Status, *, error: str | None = None) -> Receipt | None:
        with self.conn.transaction():
            row = self.conn.execute(
                "UPDATE intake_receipts SET status = %s, attempt_started = false, ticket = NULL, "
                'relay_chat_id = NULL, relay_message_id = NULL, error = %s, updated_at = now() '
                "WHERE id = %s AND status = 'pending' AND NOT attempt_started "
                'AND ticket IS NULL AND relay_chat_id IS NULL AND relay_message_id IS NULL '
                f'RETURNING {_RECEIPT_COLUMNS}',
                (status, None if error is None else error[:500], receipt_id)).fetchone()
        return None if row is None else receipt_from_row(row)

    def claim(self, receipt_id: uuid.UUID, *, generation=None, asset_id=None) -> Receipt | None:
        with self.conn.transaction():
            asset = self.conn.execute('SELECT a.id, a.trashed_at, a.generation, a.retired '
                                      'FROM intake_receipts r JOIN intake_assets a '
                                      'ON a.id = r.asset_id WHERE r.id = %s FOR UPDATE OF a', (receipt_id,)).fetchone()
            if not asset or asset['retired']:
                return None
            allowed_trashed = (generation is not None and asset_id is not None
                               and int(asset['generation']) == int(generation)
                               and str(asset['id']) == str(asset_id))
            if asset['trashed_at'] is not None and not allowed_trashed:
                return None
            row = self.conn.execute(
                "UPDATE intake_receipts SET status = 'pending', attempt_started = false, error = NULL, ticket = NULL, updated_at = now() "
                "WHERE id = %s AND (status = 'absent' OR (lane = 'forward' AND status = 'unknown' "
                "AND NOT attempt_started AND ticket IS NULL AND relay_message_id IS NULL)) "
                "AND NOT EXISTS (SELECT 1 FROM intake_receipts other WHERE other.asset_id = intake_receipts.asset_id "
                "AND other.id <> intake_receipts.id AND other.status IN ('sent', 'pending', 'unknown') "
                "AND NOT (other.lane = 'forward' AND other.status = 'unknown' AND NOT other.attempt_started "
                "AND other.ticket IS NULL AND other.relay_message_id IS NULL)) "
                f"RETURNING {_RECEIPT_COLUMNS}", (receipt_id,)).fetchone()
        return None if row is None else receipt_from_row(row)

    def start_delivery(self, receipt_ids: list[uuid.UUID], *, ticket: str | None = None,
                       atomic: bool = False, tickets: dict[uuid.UUID, str] | None = None) -> set[uuid.UUID]:
        with self.conn.transaction():
            if self.before_delivery is not None:
                self.before_delivery()
            if atomic:
                locked = self.conn.execute('SELECT id,status,attempt_started FROM intake_receipts '
                                           'WHERE id = ANY(%s) ORDER BY id FOR UPDATE', (receipt_ids,)).fetchall()
                if len(locked) != len(set(receipt_ids)) or any(r['status'] != 'pending' or r['attempt_started'] for r in locked):
                    return set()
            if tickets:
                for receipt_id, marker in tickets.items():
                    if receipt_id in receipt_ids:
                        self.conn.execute('UPDATE intake_receipts SET ticket = %s WHERE id = %s', (marker, receipt_id))
            rows = self.conn.execute(
                "UPDATE intake_receipts SET attempt_started = true, ticket = COALESCE(%s, ticket), updated_at = now() "
                "WHERE id = ANY(%s) AND status = 'pending' AND NOT attempt_started RETURNING id", (ticket, receipt_ids))
            return {row['id'] for row in rows}

    def observe_relay(self, event: RelayEvent, *, header_only: bool = False) -> Registered:
        relay = (event.chat_id, event.message_id)
        with self.conn.transaction():
            self._lock_relay(relay)
            seen = self.conn.execute(
                f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE relay_chat_id = %s AND relay_message_id = %s '
                'FOR UPDATE', relay).fetchone()
            if seen is not None:
                row = self.conn.execute(
                    f'SELECT {_ASSET_READ} FROM intake_assets WHERE id = %s', (seen['asset_id'],)).fetchone()
                return Registered(asset_from_row(row), receipt_from_row(seen), created=False, fresh=False)
            new = observed_asset(event)
            row, created = self._find_or_insert(new)
            asset = asset_from_row(row, new.bot)
            # 事件先于发送回执到达：素材只有一条在途发送回执时，直接把它结案为送达。
            open_rows = self.conn.execute(
                f'SELECT {_RECEIPT_COLUMNS} FROM intake_receipts WHERE asset_id = %s AND status = ANY(%s) '
                'AND lane = ANY(%s) FOR UPDATE', (asset.id, list(OPEN), list(SEND_LANES))).fetchall()
            # A forwarded header cannot identify an in-flight send or an authored copy.
            if asset.generation or (header_only and open_rows):
                raise IntakeConflict('来源转发等待授权账号核对逐成员媒体回执。')
            if len(open_rows) == 1:
                merged = self.conn.execute(
                    "UPDATE intake_receipts SET status = 'sent', relay_chat_id = %s, relay_message_id = %s, "
                    f"  error = NULL, updated_at = now() WHERE id = %s RETURNING {_RECEIPT_COLUMNS}",
                    (relay[0], relay[1], open_rows[0]['id'])).fetchone()
                return Registered(asset, receipt_from_row(merged), created, fresh=True)
            row = self.conn.execute(
                'INSERT INTO intake_receipts (id, asset_id, lane, dedupe_key, status, relay_chat_id, relay_message_id) '
                "VALUES (%s, %s, 'relay', %s, 'sent', %s, %s) "
                f'RETURNING {_RECEIPT_COLUMNS}',
                (uuid.uuid4(), asset.id, relay_key(*relay), relay[0], relay[1])).fetchone()
            return Registered(asset, receipt_from_row(row), created, fresh=True)

    def _lock_relay(self, relay: tuple[int, int]) -> None:
        # 发送回执和频道更新并发到达时，共用同一个中转消息锁。
        self.conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                          (f'intake-relay:{relay[0]}:{relay[1]}',))


def _parse_cursor(cursor: str) -> tuple[str, str, str, str, str, str]:
    parts = cursor.split('|')
    if len(parts) != 6 or parts[0] not in ('2', '3'):
        raise ValueError('分页游标无效')
    try:
        int(parts[1])
        int(parts[2])
        if parts[0] == '2':
            int(parts[3])
        int(parts[4])
        uuid.UUID(parts[5])
    except ValueError:
        raise ValueError('分页游标无效') from None
    return parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]


def observed_asset(event: RelayEvent) -> NewAsset:
    """把中转频道的一条消息翻译成登记请求。直接投进频道、来源不明的，就不带来源身份。"""
    carries = event.carries
    if isinstance(carries, SourceRef):
        return NewAsset(origin='relay', media=event.media, ref=carries, album=event.album)
    if isinstance(carries, BotRef):
        return NewAsset(origin='relay', media=event.media, bot=carries)
    # 来源不明：相册位置只对已知来源有意义，直接投递的顺序由各成员真实的中转消息 ID 保留。
    return NewAsset(origin='relay', media=event.media)
