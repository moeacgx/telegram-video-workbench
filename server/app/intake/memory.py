"""进程内收片存储：与 PgIntakeStore 同一套唯一键与归并规则，供离线用例和 Demo 使用。

它不是生产存储：不持久、不跨进程。唯一键与 migrations/0003_intake.sql 一一对应，
同一组服务用例也会在设置了 WVB_TEST_DATABASE_URL 时对 PostgreSQL 再跑一遍。
"""
from __future__ import annotations

import itertools
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime

from ..topics import asset_chat_key
from .model import Asset, BotRef, Lane, NewAsset, Receipt, Registered, RelayEvent, SourceRef, Status, relay_key
from .store import (
    MAX_ALBUM_EXTRA, OPEN, SEND_LANES, AssetPage, AssetQuery, IntakeConflict, ListedAsset, _parse_cursor,
    album_identity, check_settle, observed_asset,
)


class MemoryIntakeStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()  # 一把锁 = 一个事务
        self._assets: dict[uuid.UUID, Asset] = {}
        self._by_source: dict[tuple[int, int, str], uuid.UUID] = {}      # intake_assets_source_message
        self._by_bot: dict[tuple[int, int, int], uuid.UUID] = {}    # intake_bot_messages_identity
        self._receipts: dict[uuid.UUID, Receipt] = {}
        self._by_key: dict[str, uuid.UUID] = {}                     # intake_receipts_key
        self._by_relay: dict[tuple[int, int], uuid.UUID] = {}       # intake_receipts_relay_message
        self._order: list[uuid.UUID] = []                           # created_at 顺序
        self._ticks = itertools.count(1)
        self._born: dict[uuid.UUID, tuple[int, datetime]] = {}      # 素材登记顺序与时间

    def register_copy(self, new: NewAsset, plan: dict) -> Registered:
        raise IntakeConflict('重采需要持久化确认和任务租约。')

    # -- 查询 --
    def asset(self, asset_id: uuid.UUID) -> Asset | None:
        with self._lock:
            return self._assets.get(asset_id)

    def receipt(self, key: str) -> Receipt | None:
        with self._lock:
            rid = self._by_key.get(key)
            return None if rid is None else self._receipts[rid]

    def receipts(self, asset_id: uuid.UUID) -> list[Receipt]:
        with self._lock:
            receipts = [self._receipts[r] for r in self._order if r in self._receipts
                        and self._receipts[r].asset_id == asset_id]
            return sorted(receipts, key=lambda r: r.lane == 'titlecopy' and r.status == 'sent', reverse=True)

    def delivery_receipt_for_ticket(self, ticket: str) -> Receipt | None:
        with self._lock:
            return next((r for r in self._receipts.values() if r.ticket == ticket), None)

    def receipt_for_relay(self, relay_chat: int, relay_message: int) -> Receipt | None:
        with self._lock:
            rid = self._by_relay.get((relay_chat, relay_message))
            return self._receipts.get(rid) if rid is not None else None

    def register_title_copy(self, asset_id: uuid.UUID, key: str, ticket: str) -> Receipt:
        with self._lock:
            return self._insert(Receipt(uuid.uuid4(), asset_id, 'titlecopy', key, 'pending',
                                        ticket=ticket, attempt_started=True))

    def album(self, chat_id: int, group_id: int, account: str | None = None) -> list[Asset]:
        with self._lock:
            members = [a for a in self._assets.values()
                       if a.ref and a.album and a.ref.chat_id == chat_id
                       and a.album.group_id == group_id
                       and (a.ref.account or '') == (account or '')]
            ordered = sorted(members, key=lambda a: a.ref.message_id)
            return [replace(a, album=replace(a.album, index=i, size=a.album.size if (a.album.size or 0) >= i else None))
                    for i, a in enumerate(ordered, 1)]

    def album_groups(self, chat_id: int, account: str | None, message_ids) -> dict[int, int]:
        wanted = {int(value) for value in message_ids}
        with self._lock:
            return {
                a.ref.message_id: int(a.album.group_id)
                for a in self._assets.values()
                if a.ref is not None and a.album is not None
                and a.ref.chat_id == chat_id
                and (a.ref.account or '') == (account or '')
                and a.ref.message_id in wanted
            }

    def list_assets(self, query: AssetQuery) -> AssetPage:
        with self._lock:
            assets = [a for a in self._assets.values()
                      if not a.trashed
                      if query.received_from is None or (a.media.kind=='video' and query.received_from<=self._born[a.id][1]<query.received_until)
                      if query.search.casefold() in f'{a.media.file_name or ""} {a.media.caption or ""}'.casefold()
                      and (query.receipts is None or any(r.id in query.receipts and r.status=='sent' for r in self.receipts(a.id)))
                      and (query.chats is None or (a.ref is not None
                           and asset_chat_key(a.ref.chat_id, a.ref.account) in query.chats))
                      and (query.topic_id is None or (a.ref is not None and a.ref.topic_id == query.topic_id))]
            parsed_cursor = _parse_cursor(query.cursor) if query.cursor is not None else None
            legacy = parsed_cursor is not None and parsed_cursor[0] == '2'

            def group_key(a: Asset) -> str | tuple[int, str, int] | None:
                if a.album is None or a.ref is None:
                    return None
                if legacy:
                    return (a.ref.chat_id, a.ref.account or '', a.album.group_id)
                return album_identity(a.ref.chat_id, a.ref.account, a.ref.topic_id, a.album.group_id)

            first: dict[str | tuple[int, str, int], int] = {}
            first_born: dict[str | tuple[int, str, int], datetime] = {}
            for a in assets:
                key = group_key(a)
                if key is not None:
                    first[key] = min(first.get(key, a.ref.message_id), a.ref.message_id)
                    first_born[key] = min(first_born.get(key, self._born[a.id][1]), self._born[a.id][1])

            relay_ids: dict[uuid.UUID, int] = {}
            for a in assets:
                delivered = next((r for r in self.receipts(a.id)
                                  if r.status == 'sent' and r.lane != 'titlecopy' and r.relay), None)
                if delivered is not None:
                    relay_ids[a.id] = delivered.relay[1]
            album_relay: dict[str | tuple[int, str, int], int] = {}
            for a in assets:
                key = group_key(a)
                if key is not None and a.id in relay_ids:
                    album_relay[key] = min(album_relay.get(key, relay_ids[a.id]), relay_ids[a.id])

            def key(a: Asset) -> tuple[int, int, str | int, int, str]:
                key_group = group_key(a)
                album_key: str | int = (a.album.group_id if a.album is not None else 0) if legacy else (key_group or '')
                album_id = album_relay.get(key_group) if key_group is not None else None
                relay_id = album_id if album_id is not None else relay_ids.get(a.id)
                if relay_id is not None:
                    sort_kind = 1
                    sort_value = -relay_id
                    rank = -relay_ids.get(a.id, relay_id)
                elif a.album is not None and a.ref is not None:
                    sort_kind = 0
                    sort_value = -int(first_born[key_group].timestamp() * 1_000_000)
                    rank = -a.ref.message_id
                else:
                    sort_kind = 0
                    sort_value = -int(self._born[a.id][1].timestamp() * 1_000_000)
                    rank = 0
                return sort_kind, sort_value, album_key, rank, str(a.id)

            ranked = sorted(assets, key=key, reverse=True)
            if parsed_cursor is not None:
                _, sort_kind, sort_value, sort_album, rank, last = parsed_cursor
                bound = (int(sort_kind), int(sort_value), int(sort_album) if legacy else sort_album,
                         int(rank), last)
                ranked = [a for a in ranked if key(a) < bound]
            selected = ranked[:query.limit]
            if query.keep_albums and selected and len(ranked) > len(selected):
                want = group_key(selected[-1])
                if want is not None:
                    extra = 0
                    while len(ranked) > len(selected) and extra < MAX_ALBUM_EXTRA:
                        if group_key(ranked[len(selected)]) != want:
                            break
                        selected.append(ranked[len(selected)])
                        extra += 1
            more = len(ranked) > len(selected)
            page = selected
            items = []
            album_members: dict[str | tuple[int, str, int], dict[uuid.UUID, Asset]] = {}
            for a in page:
                mine = self.receipts(a.id)
                sent = [r for r in mine if r.status == 'sent']
                delivery = sent[0] if sent else (mine[-1] if mine else None)
                group = group_key(a)
                if group is not None:
                    if group not in album_members:
                        if legacy:
                            members = sorted(
                                (member for member in self._assets.values()
                                 if member.ref is not None and member.album is not None
                                 and member.ref.chat_id == a.ref.chat_id
                                 and member.album.group_id == a.album.group_id
                                 and (member.ref.account or '') == (a.ref.account or '')),
                                key=lambda member: member.ref.message_id)
                        else:
                            members = sorted(
                                (member for member in self._assets.values()
                                 if not member.trashed and group_key(member) == group),
                                key=lambda member: member.ref.message_id)
                        album_members[group] = {
                            member.id: replace(member, album=replace(
                                member.album, index=index,
                                size=member.album.size if (member.album.size or 0) >= index else None))
                            for index, member in enumerate(members, 1)}
                    a = album_members[group][a.id]
                items.append(ListedAsset(a, delivery, self._born[a.id][1]))
            nxt = None
            if more and page:
                k, s, album_key, r, i = key(page[-1])
                version = '2' if legacy else '3'
                nxt = f'{version}|{k}|{s}|{album_key}|{r}|{i}'
            return AssetPage(items, nxt, len(assets))

    @property
    def asset_count(self) -> int:
        return len(self._assets)

    @property
    def receipt_count(self) -> int:
        return len(self._receipts)

    # -- 写入 --
    def _fill(self, asset: Asset, new: NewAsset) -> Asset:
        ref = asset.ref
        if ref is not None and ref.topic_id is None and new.ref is not None and new.ref.topic_id is not None:
            ref = SourceRef(ref.chat_id, ref.message_id, new.ref.topic_id,
                            account=ref.account or (new.ref.account if new.ref else None))
        album = asset.album if asset.album is not None else new.album
        media = asset.media
        if not media.caption and new.media.caption:
            media = replace(media, caption=new.media.caption)
        if not media.file_name and new.media.file_name:
            media = replace(media, file_name=new.media.file_name)
        if ref is asset.ref and album is asset.album and media is asset.media:
            return asset
        asset = replace(asset, ref=ref, album=album, media=media)
        self._assets[asset.id] = asset
        return asset

    def _link_bot(self, asset_id: uuid.UUID, bot: BotRef) -> None:
        key = (bot.bot_id, bot.chat_id, bot.message_id)
        owner = self._by_bot.setdefault(key, asset_id)
        if owner != asset_id:
            raise IntakeConflict(f'私聊消息 {bot} 已登记到另一个素材')

    def _find_or_insert(self, new: NewAsset) -> tuple[Asset, bool]:
        found = None
        if new.bot is not None:
            found = self._by_bot.get((new.bot.bot_id, new.bot.chat_id, new.bot.message_id))
        if found is None and new.ref is not None:
            found = self._by_source.get((new.ref.chat_id, new.ref.message_id, new.ref.account or ''))
        if found is not None:
            asset = self._fill(self._assets[found], new)
            created = False
        else:
            asset = Asset(id=uuid.uuid4(), origin=new.origin, media=new.media, ref=new.ref, album=new.album)
            self._assets[asset.id] = asset
            self._born[asset.id] = (next(self._ticks), datetime.now(UTC))
            if new.ref is not None:
                self._by_source[(new.ref.chat_id, new.ref.message_id, new.ref.account or '')] = asset.id
            created = True
        if new.bot is not None:
            self._link_bot(asset.id, new.bot)
            asset = replace(asset, bot=new.bot)
        return asset, created

    def _insert(self, receipt: Receipt) -> Receipt:
        if receipt.key in self._by_key:
            raise IntakeConflict(f'回执键 {receipt.key} 已存在')
        if receipt.relay is not None and receipt.relay in self._by_relay:
            raise IntakeConflict(f'中转消息 {receipt.relay} 已被认领')
        self._receipts[receipt.id] = receipt
        self._by_key[receipt.key] = receipt.id
        if receipt.relay is not None:
            self._by_relay[receipt.relay] = receipt.id
        self._order.append(receipt.id)
        return receipt

    def _update(self, receipt: Receipt) -> Receipt:
        old = self._receipts[receipt.id]
        if old.relay is not None and old.relay != receipt.relay:
            self._by_relay.pop(old.relay, None)
        if receipt.relay is not None:
            owner = self._by_relay.get(receipt.relay)
            if owner is not None and owner != receipt.id:
                raise IntakeConflict(f'中转消息 {receipt.relay} 已被认领')
            self._by_relay[receipt.relay] = receipt.id
        self._receipts[receipt.id] = receipt
        return receipt

    def _delete(self, receipt: Receipt) -> None:
        del self._receipts[receipt.id]
        del self._by_key[receipt.key]
        if receipt.relay is not None:
            self._by_relay.pop(receipt.relay, None)

    def register(self, new: NewAsset, lane: Lane, key: str, *, reuse_delivered: bool = False) -> Registered:
        with self._lock:
            asset, created = self._find_or_insert(new)
            existing = self.receipt(key)
            if existing is not None:
                if existing.asset_id != asset.id:
                    raise IntakeConflict(f'回执 {key} 属于另一个素材')
                return Registered(asset, existing, created, fresh=False)
            if reuse_delivered:
                mine = self.receipts(asset.id)
                delivered = next((r for r in mine if r.status == 'sent'), None) or next(
                    (r for r in mine if r.status in OPEN), None)
                if delivered is not None:
                    return Registered(asset, delivered, created, fresh=False)
            receipt = self._insert(Receipt(id=uuid.uuid4(), asset_id=asset.id, lane=lane, key=key, status='pending'))
            return Registered(asset, receipt, created, fresh=True)

    def settle(self, receipt_id: uuid.UUID, status: Status, *, relay: tuple[int, int] | None = None,
               error: str | None = None, ticket: str | None = None) -> Receipt:
        with self._lock:
            current = self._receipts.get(receipt_id)
            if current is None:
                raise LookupError(f'回执 {receipt_id} 不存在')
            keep = check_settle(current, status, relay)
            if keep is not None:
                return keep
            if relay is not None:
                other_id = self._by_relay.get(relay)
                if other_id is not None and other_id != receipt_id:
                    other = self._receipts[other_id]
                    if other.asset_id != current.asset_id or other.lane != 'relay':
                        raise IntakeConflict(f'中转消息 {relay} 已被回执 {other.key} 认领')
                    self._delete(other)
            return self._update(replace(current, status=status, relay=relay,
                                        error=None if error is None else error[:500],
                                        ticket=ticket if ticket is not None else current.ticket,
                                        attempt_started=False if status == 'absent' else current.attempt_started))

    def claim(self, receipt_id: uuid.UUID, *, generation=None, asset_id=None) -> Receipt | None:
        with self._lock:
            current = self._receipts.get(receipt_id)
            asset = None if current is None else self._assets.get(current.asset_id)
            allowed_trashed = (asset is not None and asset.trashed and generation is not None
                               and asset_id is not None and asset.generation == generation
                               and str(asset.id) == str(asset_id))
            if current is None or asset is None or (asset.trashed and not allowed_trashed):
                return None
            if current.unstarted_forward or current.status == 'absent':
                if any(r.id != current.id and (r.status == 'sent' or r.status in OPEN)
                       and not r.unstarted_forward
                       for r in self.receipts(current.asset_id)):
                    return None
            else:
                return None
            return self._update(replace(current, status='pending', error=None, ticket=None, attempt_started=False))

    def settle_unstarted(self, receipt_id: uuid.UUID, status: Status, *, error: str | None = None) -> Receipt | None:
        with self._lock:
            current = self._receipts.get(receipt_id)
            if (current is None or current.status != 'pending' or current.attempt_started
                    or current.ticket is not None or current.relay is not None):
                return None
            return self._update(replace(current, status=status, error=None if error is None else error[:500],
                                        ticket=None, attempt_started=False))

    def other_delivery(self, asset_id: uuid.UUID, *, exclude: uuid.UUID | None = None) -> Receipt | None:
        with self._lock:
            found = [r for r in self.receipts(asset_id)
                     if r.id != exclude and r.status in ('sent', *OPEN) and not r.unstarted_forward]
            if not found:
                return None
            return next((r for r in found if r.status == 'sent'), found[0])

    def start_delivery(self, receipt_ids: list[uuid.UUID], *, ticket: str | None = None,
                       atomic: bool = False, tickets: dict[uuid.UUID, str] | None = None) -> set[uuid.UUID]:
        with self._lock:
            if atomic and any((r := self._receipts.get(value)) is None or r.status != 'pending' or r.attempt_started
                              for value in receipt_ids):
                return set()
            started = set()
            for receipt_id in receipt_ids:
                receipt = self._receipts[receipt_id]
                if receipt.status == 'pending' and not receipt.attempt_started:
                    self._update(replace(receipt, attempt_started=True,
                                         ticket=(tickets or {}).get(receipt_id) or ticket or receipt.ticket))
                    started.add(receipt_id)
            return started

    def observe_relay(self, event: RelayEvent) -> Registered:
        relay = (event.chat_id, event.message_id)
        with self._lock:
            seen = self._by_relay.get(relay)
            if seen is not None:
                receipt = self._receipts[seen]
                return Registered(self._assets[receipt.asset_id], receipt, created=False, fresh=False)
            asset, created = self._find_or_insert(observed_asset(event))
            open_ = [r for r in self.receipts(asset.id) if r.status in OPEN and r.lane in SEND_LANES]
            if len(open_) == 1:
                merged = self._update(replace(open_[0], status='sent', relay=relay, error=None))
                return Registered(asset, merged, created, fresh=True)
            receipt = self._insert(Receipt(id=uuid.uuid4(), asset_id=asset.id, lane='relay',
                                           key=relay_key(*relay), status='sent', relay=relay))
            return Registered(asset, receipt, created, fresh=True)
