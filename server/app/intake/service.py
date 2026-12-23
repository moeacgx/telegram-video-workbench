"""收片服务：三个入口，统一登记素材与回执。

    collect()       授权来源历史 → 先全部登记，再按相册成批发送独立副本；仅「来源允许复制 + 发送形式不支持」才下载补发
    receive_dm()    Bot 私聊收件 → 登记后由 Bot 复制进中转频道；不需要任何来源账号
    observe_relay() 中转频道里出现的消息（含直接投进频道的）→ 与已有发送回执归并
    reconcile()     结果未知的回执先核对，核对前不重发

每次投递前先在库里开一条 pending 回执（TGClone delivery_guard 的「先预留、再发送」）；
重复事件算出同一个去重键，拿不到新回执就不会再发一次。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterable, Sequence

from .model import (
    Asset, BotMessage, BotRef, Decision, Lookup, NewAsset, Receipt, RelayEvent, Sent, SourceMessage, SourcePolicy,
    SourceRef, decide, dm_key, forward_key, resend_key,
)
from .store import IntakeStore
from .transport import BotTransport, SourceTransport, failed


class NotAuthorized(PermissionError):
    """来源没有授权（不在配置里、没有可用账号、消息不在授权范围）。不会发起任何读取或转发。"""


class IntakeUnavailable(RuntimeError):
    """需要的传输适配器没有注入。"""


class BatchYield(RuntimeError):
    """Yield a long collection after a complete batch so the worker can reschedule."""


@dataclass(frozen=True)
class Result:
    """一次入口调用的结果。

    receipt 是这条素材此刻的有效回执（补发过就是补发回执）。
    duplicate=True 表示这次调用没有发起新的投递，也没有新登记中转消息。
    decision 是最后一次投递结果之后的处置（见 model.decide）；没有投递就为 None。
    """

    asset: Asset
    receipt: Receipt
    duplicate: bool
    decision: Decision | None = None


Lookuper = Callable[[Receipt], Awaitable[Lookup]]


def _batches(messages: Sequence[SourceMessage]) -> list[list[SourceMessage]]:
    """同一相册的成员合成一批并按序号排好；各批按最早的消息 ID 排序（历史时间顺序）。"""
    seen: set[tuple[int, int]] = set()
    singles: list[list[SourceMessage]] = []
    albums: dict[tuple[int, int | None, int], list[SourceMessage]] = {}
    for message in messages:
        key = (message.ref.chat_id, message.ref.message_id)
        if key in seen:
            continue  # 同一批里重复选中的消息只处理一次
        seen.add(key)
        if message.album is None:
            singles.append([message])
        else:
            albums.setdefault((message.ref.chat_id, message.ref.topic_id, message.album.group_id), []).append(message)
    for group_id, members in albums.items():
        if len(members) > 10:
            raise ValueError('原相册所选视频超过 Telegram 单组 10 条上限，未拆开发送。')
        members.sort(key=lambda m: m.album.index)
        indexes = [m.album.index for m in members]
        if len(set(indexes)) != len(indexes):
            raise ValueError(f'相册 {group_id} 有重复的成员序号 {indexes}')
        sizes = {m.album.size for m in members} - {None}
        if len(sizes) > 1:
            raise ValueError(f'相册 {group_id} 的成员数不一致 {sorted(sizes)}')
    batches = singles + list(albums.values())
    return sorted(batches, key=lambda batch: min(m.ref.message_id for m in batch))


def _bot_from_key(key: str) -> BotRef:
    _, bot_id, chat_id, message_id = key.split(':')
    return BotRef(int(bot_id), int(chat_id), int(message_id))


class IntakeService:
    def __init__(self, store: IntakeStore, *, relay_chat_id: int,
                 source: SourceTransport | None = None, bot: BotTransport | None = None,
                 recover_pending: bool = False, resend_marker: Callable[[SourceRef], str] | None = None):
        if not isinstance(relay_chat_id, int) or relay_chat_id <= 0:
            raise ValueError('中转频道 ID 必须是正整数')
        self.store = store
        self.relay_chat_id = relay_chat_id
        self.source = source
        self.bot = bot
        self.recover_pending = recover_pending
        self.resend_marker = resend_marker

    # ---- 共用步骤 ----------------------------------------------------------------------
    def _settle(self, receipt: Receipt, sent: Sent) -> Receipt:
        relay = (self.relay_chat_id, sent.message_id) if sent.outcome == 'sent' else None
        return self.store.settle(receipt.id, sent.outcome, relay=relay, error=sent.error, ticket=sent.ticket)

    async def _check(self, receipt: Receipt, lookup: Lookuper) -> Receipt:
        """核对一条结果未知（或在途后中断）的回执。核对本身失败时保持 unknown。"""
        try:
            found = await lookup(receipt)
        except Exception as exc:  # noqa: BLE001 — 核对失败仍是未知，记下原因，不重发
            if type(exc).__name__ == 'FloodWaitError':
                # Reconcile only read the relay after a send. Preserve the
                # receipt as retryable instead of treating this as a pre-send
                # auto-listen deferral that could drop an already started send.
                exc.post_send = True
                raise
            if receipt.status == 'unknown' or receipt.attempt_started:
                return self.store.settle(receipt.id, 'unknown', error=f'核对失败：{type(exc).__name__}: {exc}')
            return receipt
        if found.found:
            return self.store.settle(receipt.id, 'sent', relay=(self.relay_chat_id, found.message_id))
        return self.store.settle(receipt.id, 'absent')

    async def _prepare(self, receipt: Receipt, fresh: bool, lookup: Lookuper) -> tuple[Receipt, bool]:
        """返回 (回执, 是否归我投递)。未知先核对；核对为未送达后要先占到回执才能重发。"""
        if fresh:
            return receipt, True
        if receipt.unstarted_forward:
            # Older workers marked unsent album members unknown. There is no message to look up.
            if not self.recover_pending:
                return receipt, False
        elif receipt.status == 'unknown' or (self.recover_pending and receipt.status == 'pending' and receipt.attempt_started):
            receipt = await self._check(receipt, lookup)
        if self.recover_pending and receipt.status == 'pending' and not receipt.attempt_started:
            return receipt, True
        if receipt.status == 'absent' or receipt.unstarted_forward:
            claimed = self.store.claim(receipt.id)
            if claimed is not None:
                return claimed, True
            other = self.store.other_delivery(receipt.asset_id, exclude=receipt.id)
            if other is not None:
                return other, False
            receipt = self.store.receipt(receipt.key) or receipt
        return receipt, False

    # ---- 入口一：授权来源历史 ------------------------------------------------------------
    def _authorize(self, policy: SourcePolicy, messages: Iterable[SourceMessage]) -> str:
        if self.source is None:
            raise IntakeUnavailable('没有注入来源传输适配器，不能采集来源历史')
        if not policy.account:
            raise NotAuthorized(f'来源 {policy.chat_id} 没有授权账号，不读取也不转发')
        for message in messages:
            if message.ref.chat_id != policy.chat_id:
                raise NotAuthorized(f'消息 {message.ref} 不属于授权来源 {policy.chat_id}')
            if policy.ordinary_group and message.ref.account != policy.account:
                raise NotAuthorized(f'消息 {message.ref} 不属于当前来源账号')
            if policy.kind == 'channel' and message.ref.topic_id is not None:
                raise ValueError(f'频道消息 {message.ref} 不能带话题')
            if policy.topic_id is not None and message.ref.topic_id != policy.topic_id:
                raise NotAuthorized(f'消息 {message.ref} 不在授权的话题 {policy.topic_id} 里')
        return policy.account

    async def _forward(self, account: str, refs: list[SourceRef]) -> list[Sent]:
        try:
            answers = list(await self.source.forward(account, refs))
        except Exception as exc:  # noqa: BLE001 — 认得出的拒绝按类记，其余都是结果未知
            if type(exc).__name__ == 'FloodWaitError':
                raise
            return [failed(exc)] * len(refs)
        if len(answers) != len(refs) or not all(isinstance(a, Sent) for a in answers):
            note = f'适配器返回 {len(answers)} 条结果，请求了 {len(refs)} 条：无法逐成员对应'
            return [Sent(outcome='unknown', error=note)] * len(refs)
        return answers

    async def _resend(self, account: str, policy: SourcePolicy, message: SourceMessage, forward: Receipt) -> Result:
        decision = decide('unsupported_form', allow_copy_media=policy.allow_copy_media)
        asset = self.store.asset(forward.asset_id)
        if decision != 'resend':
            return Result(asset, forward, duplicate=False, decision=decision)
        generation = asset.generation if asset is not None else 0
        reg = self.store.register(NewAsset(origin='source', media=message.media, ref=message.ref, album=message.album),
                                  'resend', resend_key(message.ref, generation))
        receipt, own = await self._prepare(
            reg.receipt, reg.fresh, lambda r: self.source.lookup(account, message.ref, r))
        marker = self.resend_marker(message.ref) if own and self.resend_marker else None
        if not own or receipt.id not in self.store.start_delivery([receipt.id], ticket=marker):
            return Result(reg.asset, self.store.receipt(receipt.key) or receipt, duplicate=True)
        try:
            sent = await self.source.resend(account, message.ref, message.media)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == 'FloodWaitError':
                try:
                    self.store.settle(receipt.id, 'absent',
                                      error=f'Telegram 限流，请等待 {getattr(exc, "seconds", 0)} 秒。')
                except Exception:
                    pass
                raise
            sent = failed(exc)
        receipt = self._settle(receipt, sent)
        if receipt.status == 'sent' and sent.message_id is not None and receipt.ticket:
            cleaner = getattr(self.source, 'clear_copy_marker', None)
            if cleaner is not None:
                await cleaner(account, [(sent.message_id, receipt.ticket)])
        # 补发只做一次：补发本身再报「形式不支持」也不会再补。
        return Result(reg.asset, receipt, duplicate=False,
                      decision=decide(sent.outcome, allow_copy_media=policy.allow_copy_media, already_resent=True))

    async def collect(self, policy: SourcePolicy, messages: Sequence[SourceMessage], *,
                       on_result: Callable[[Result], None] | None = None, copies=None,
                       should_yield: Callable[[], bool] | None = None) -> list[Result]:
        """采集一批授权来源消息。返回结果按实际处理顺序（相册按成员序号）。"""
        account = self._authorize(policy, messages)
        batches = _batches(messages)
        # 先把本批选中的源消息全部登记下来，再开始转发。
        copies = copies or {}

        def register(m):
            new = NewAsset(origin='source', media=m.media, ref=m.ref, album=m.album)
            if m.ref.message_id in copies:
                return self.store.register_copy(new, copies[m.ref.message_id])
            return self.store.register(new, 'forward', forward_key(m.ref), reuse_delivered=True)

        regs = {}
        registered = 0
        for batch in batches:
            for m in batch:
                regs[(m.ref.chat_id, m.ref.message_id)] = register(m)
                registered += 1
                if registered % 25 == 0:
                    await asyncio.sleep(0)
        results: list[Result] = []
        for batch_index, batch in enumerate(batches):
            done: dict[tuple[int, int], Result] = {}
            to_send: list[tuple[SourceMessage, Receipt]] = []
            progressed = False
            for m in batch:
                reg = regs[(m.ref.chat_id, m.ref.message_id)]
                if m.ref.message_id in copies:
                    # A reclaimed job can verify a started send, never claim a second send.
                    receipt = reg.receipt
                    if receipt.attempt_started and receipt.status in ('pending', 'unknown'):
                        receipt = await self.reconcile(receipt.key, policy=policy)
                    if receipt.status == 'absent':
                        plan = copies[m.ref.message_id]
                        claimed = self.store.claim(receipt.id, generation=int(plan['generation']),
                                                   asset_id=reg.asset.id)
                        if claimed is not None:
                            receipt = claimed
                    if receipt.status == 'pending' and not receipt.attempt_started:
                        to_send.append((m, receipt))
                    else:
                        done[(m.ref.chat_id, m.ref.message_id)] = Result(reg.asset, receipt, duplicate=True)
                    continue
                if (reg.asset.trashed
                        or reg.receipt.key != forward_key(m.ref, reg.asset.generation)):  # 已经经由私聊或频道送达/在途，不再转发一份
                    done[(m.ref.chat_id, m.ref.message_id)] = Result(reg.asset, reg.receipt, duplicate=True)
                    continue
                receipt, own = await self._prepare(
                    reg.receipt, reg.fresh, lambda r, ref=m.ref: self.source.lookup(account, ref, r))
                if own:
                    to_send.append((m, receipt))
                else:
                    done[(m.ref.chat_id, m.ref.message_id)] = Result(reg.asset, receipt, duplicate=True)
            # Previously delivered members are already complete. Keep the remaining
            # selection together, and wait if any sibling still has an uncertain outcome.
            if to_send and any(item.receipt.status != 'sent' for item in done.values()):
                blocked = any(item.receipt.done and item.receipt.status != 'sent' for item in done.values())
                for m, receipt in to_send:
                    key = (m.ref.chat_id, m.ref.message_id)
                    if blocked:
                        receipt = self.store.settle(receipt.id, 'unknown', error='同组有视频无法投递，请重新选择可用视频。')
                    done[key] = Result(regs[key].asset, receipt, duplicate=True)
                to_send = []
            if to_send:
                progressed = True
                tickets = None
                prepare = getattr(self.source, 'prepare_forward', None)
                if prepare is not None:
                    try:
                        markers = await prepare(account, [m.ref for m, _ in to_send])
                        tickets = {receipt.id: markers[m.ref] for m, receipt in to_send}
                    except Exception as exc:
                        if type(exc).__name__ == 'FloodWaitError':
                            if on_result is not None:
                                for m, receipt in to_send:
                                    key = (m.ref.chat_id, m.ref.message_id)
                                    current = self.store.receipt(receipt.key) or receipt
                                    on_result(Result(regs[key].asset, current, duplicate=False))
                            raise
                        for m, receipt in to_send:
                            key = (m.ref.chat_id, m.ref.message_id)
                            settled = self._settle(receipt, failed(exc))
                            done[key] = Result(regs[key].asset, settled, duplicate=False,
                                decision=decide(settled.status, allow_copy_media=policy.allow_copy_media))
                        to_send = []
                claimed = self.store.start_delivery([receipt.id for _, receipt in to_send], atomic=True,
                                                     tickets=tickets) if to_send else set()
                sending = []
                for m, receipt in to_send:
                    key = (m.ref.chat_id, m.ref.message_id)
                    if receipt.id in claimed:
                        sending.append((m, receipt))
                    else:
                        current = self.store.receipt(receipt.key) or receipt
                        done[key] = Result(regs[key].asset, current, duplicate=True)
                try:
                    answers = await self._forward(account, [m.ref for m, _ in sending]) if sending else []
                except Exception as exc:
                    if type(exc).__name__ == 'FloodWaitError':
                        if getattr(exc, 'post_send', False):
                            if on_result is not None:
                                for m, receipt in sending:
                                    key = (m.ref.chat_id, m.ref.message_id)
                                    current = self.store.receipt(receipt.key) or receipt
                                    on_result(Result(regs[key].asset, current, duplicate=False))
                            raise
                        delay = getattr(exc, 'seconds', 0)
                        for _, receipt in sending:
                            try:
                                self.store.settle(receipt.id, 'absent',
                                                  error=f'Telegram 限流，请等待 {delay} 秒。')
                            except Exception:
                                pass
                        raise
                    raise
                settled_markers = []
                for (m, receipt), sent in zip(sending, answers):
                    settled = self._settle(receipt, sent)
                    asset = regs[(m.ref.chat_id, m.ref.message_id)].asset
                    done[(m.ref.chat_id, m.ref.message_id)] = Result(
                        asset, settled, duplicate=False,
                        decision=decide(settled.status, allow_copy_media=policy.allow_copy_media))
                    if settled.status == 'sent' and sent.message_id is not None and settled.ticket:
                        settled_markers.append((sent.message_id, settled.ticket))
                if settled_markers:
                    cleaner = getattr(self.source, 'clear_copy_marker', None)
                    if cleaner is not None:
                        await cleaner(account, settled_markers)
            fallback = [m for m in batch if
                        (done[(m.ref.chat_id, m.ref.message_id)].receipt.lane == 'forward'
                         and done[(m.ref.chat_id, m.ref.message_id)].receipt.status == 'unsupported_form')
                        or (done[(m.ref.chat_id, m.ref.message_id)].receipt.lane == 'resend')]
            if (len(batch) > 1 and not any(m.ref.message_id in copies for m in batch)
                    and len(fallback) == len(batch) and policy.allow_copy_media
                    and not any(result.asset.trashed for result in done.values())):
                resent = await self._resend_album(account, batch)
                done.update({(result.asset.ref.chat_id, result.asset.ref.message_id): result for result in resent})
            for m in batch:
                result = done[(m.ref.chat_id, m.ref.message_id)]
                if len(batch) == 1 and not result.asset.trashed and ((result.receipt.lane == 'forward' and result.receipt.status == 'unsupported_form')
                                        or result.receipt.lane == 'resend'):
                    result = await self._resend(account, policy, m, result.receipt)
                results.append(result)
                if on_result is not None:
                    on_result(result)
            if (progressed and should_yield is not None and batch_index + 1 < len(batches)
                    and should_yield()):
                raise BatchYield()
        return results

    async def _resend_album(self, account: str, batch: Sequence[SourceMessage]) -> list[Result]:
        pending = []
        for m in batch:
            reg = self.store.register(NewAsset(origin='source', media=m.media, ref=m.ref, album=m.album),
                                      'resend', resend_key(m.ref))
            receipt, own = await self._prepare(reg.receipt, reg.fresh,
                                              lambda r, ref=m.ref: self.source.lookup(account, ref, r))
            pending.append((m, reg.asset, receipt, own))
        if not all(own for _, _, _, own in pending):
            return [Result(asset, self.store.settle(receipt.id, 'unknown', error='补发相册回执不完整，需整组核对。')
                           if own else receipt, duplicate=True) for _, asset, receipt, own in pending]
        # Persist one marker per member before sending. One shared ticket would
        # let the same relay message incorrectly settle several source members.
        markers = {m.ref: self.resend_marker(m.ref) for m, _, _, _ in pending} if self.resend_marker else {}
        claimed = self.store.start_delivery([r.id for _, _, r, _ in pending], atomic=True,
                                            tickets={r.id: markers[m.ref] for m, _, r, _ in pending} if markers else None)
        if len(claimed) != len(pending):
            return [Result(asset, self.store.receipt(r.key) or r, duplicate=True) for _, asset, r, _ in pending]
        try:
            answers = list(await self.source.resend_batch(account, [(m.ref, m.media) for m in batch]))
            if len(answers) != len(batch) or not all(isinstance(answer, Sent) for answer in answers):
                answers = [Sent('unknown', error='补发相册回执无法逐成员对应。')] * len(batch)
        except Exception as exc:
            if type(exc).__name__ == 'FloodWaitError':
                for _, _, receipt, _ in pending:
                    try:
                        self.store.settle(receipt.id, 'absent',
                                          error=f'Telegram 限流，请等待 {getattr(exc, "seconds", 0)} 秒。')
                    except Exception:
                        pass
                raise
            answers = [failed(exc)] * len(batch)
        results = []
        settled_markers = []
        for (_, asset, receipt, _), sent in zip(pending, answers):
            settled = self._settle(receipt, sent)
            results.append(Result(asset, settled, duplicate=False,
                                  decision=decide(sent.outcome, allow_copy_media=True, already_resent=True)))
            if settled.status == 'sent' and sent.message_id is not None and settled.ticket:
                settled_markers.append((sent.message_id, settled.ticket))
        if settled_markers:
            cleaner = getattr(self.source, 'clear_copy_marker', None)
            if cleaner is not None:
                await cleaner(account, settled_markers)
        return results

    # ---- 入口二：Bot 私聊 ---------------------------------------------------------------
    async def receive_dm(self, message: BotMessage) -> Result:
        """登记私聊收件并让 Bot 复制进中转频道。

        带可信来源身份（转发头）的，与同一来源的已有素材归并；没有来源身份的每条都是新素材，
        即使文件名相同也不合并。素材已经送达或正在投递时不再复制第二份。
        """
        if self.bot is None:
            raise IntakeUnavailable('没有注入 Bot 传输适配器，不能处理私聊收件')
        reg = self.store.register(NewAsset(origin='bot_dm', media=message.media, ref=message.origin, bot=message.bot),
                                  'dm', dm_key(message.bot), reuse_delivered=True)
        if reg.asset.trashed or reg.receipt.key != dm_key(message.bot):  # 同一素材已送达或在途（来自别的入口或别的私聊）
            return Result(reg.asset, reg.receipt, duplicate=True)
        receipt, own = await self._prepare(reg.receipt, reg.fresh, lambda r: self.bot.lookup(message.bot, r))
        if not own or receipt.id not in self.store.start_delivery([receipt.id]):
            return Result(reg.asset, self.store.receipt(receipt.key) or receipt, duplicate=True)
        try:
            sent = await self.bot.copy(message.bot)
        except Exception as exc:  # noqa: BLE001
            sent = failed(exc)
        receipt = self._settle(receipt, sent)
        return Result(reg.asset, receipt, duplicate=False,
                      decision=decide(sent.outcome, allow_copy_media=False))

    # ---- 入口三：中转频道 ---------------------------------------------------------------
    def observe_relay(self, event: RelayEvent) -> Result:
        """登记中转频道里的一条消息（监听到的转发、Bot 复制，或运营直接投进频道的）。"""
        if event.chat_id != self.relay_chat_id:
            raise NotAuthorized(f'频道 {event.chat_id} 不是配置的中转频道')
        reg = self.store.observe_relay(event)
        return Result(reg.asset, reg.receipt, duplicate=not reg.fresh)

    # ---- 核对 --------------------------------------------------------------------------
    async def reconcile(self, key: str, *, policy: SourcePolicy | None = None) -> Receipt:
        """核对一条结果未知或中断在途的回执；已结案的原样返回。"""
        receipt = self.store.receipt(key)
        if receipt is None:
            raise LookupError(f'回执 {key} 不存在')
        if receipt.status not in ('unknown', 'pending') or receipt.unstarted_forward:
            return receipt
        if receipt.lane == 'dm':
            if self.bot is None:
                raise IntakeUnavailable('没有注入 Bot 传输适配器，不能核对私聊回执')
            bot = _bot_from_key(key)
            return await self._check(receipt, lambda r: self.bot.lookup(bot, r))
        if receipt.lane == 'relay':
            return receipt
        asset = self.store.asset(receipt.asset_id)
        if policy is None:
            raise NotAuthorized('核对来源回执需要该来源的授权')
        account = self._authorize(policy, [SourceMessage(ref=asset.ref, media=asset.media)])
        return await self._check(receipt, lambda r: self.source.lookup(account, asset.ref, r))
