"""收片用例的合成传输与存储夹具（本文件没有用例）。

FakeSource / FakeBot 模拟一个中转频道：送达的消息记在 channel 里，核对时按来源或私聊身份去查。
它们不连 Telegram，测试通过只说明服务正确处理了脚本给出的回答。

store 夹具默认用进程内存储；设置 WVB_TEST_DATABASE_URL（指向一次性 PostgreSQL）时，同一组用例
还会对 PgIntakeStore 跑一遍，并且只清理 intake_* 三张表。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, Sequence

import pytest

from app.intake import (
    BotRef, IntakeService, Lookup, Media, MemoryIntakeStore, PgIntakeStore, Receipt, Sent, SourcePolicy, SourceRef,
)

RELAY = 9000
SOURCE = 7001
OTHER = 7002
ACCOUNT = 'user:7200000001'
BOT = 8100000001
DSN = os.environ.get('WVB_TEST_DATABASE_URL')


def video(name: str = 'clip.mp4', size: int = 1024) -> Media:
    return Media(kind='video', file_name=name, size_bytes=size, duration_ms=12_000)


def policy(chat: int = SOURCE, *, allow_copy: bool = True, account: str | None = ACCOUNT, kind: str = 'group',
           topic: int | None = None) -> SourcePolicy:
    return SourcePolicy(chat_id=chat, allow_copy_media=allow_copy, account=account, kind=kind, topic_id=topic)


@dataclass
class Delivered:
    message_id: int
    ref: SourceRef | BotRef
    how: str


@dataclass
class Channel:
    """中转频道里真实存在的消息。消息 ID 不连续，防止有人从首条 ID 推算相册成员。"""

    ids: list[int] = field(default_factory=lambda: [501, 507, 512, 530, 533, 541, 560, 577, 590, 604, 611, 623])
    messages: list[Delivered] = field(default_factory=list)
    on_deliver: Callable[[Delivered], None] | None = None

    def deliver(self, ref: SourceRef | BotRef, how: str) -> int:
        item = Delivered(self.ids.pop(0), ref, how)
        self.messages.append(item)
        if self.on_deliver is not None:
            self.on_deliver(item)  # 模拟频道监听比发送回执先到
        return item.message_id

    def find(self, ref: SourceRef | BotRef) -> Lookup:
        hits = [m for m in self.messages if m.ref == ref]
        return Lookup(True, hits[-1].message_id) if hits else Lookup(False)


def _key(ref: SourceRef | BotRef) -> tuple:
    return (ref.chat_id, ref.message_id) if isinstance(ref, SourceRef) else (ref.bot_id, ref.chat_id, ref.message_id)


class FakeSource:
    """脚本化的来源传输。plan 中每个元素：

    'sent' 送达；'unsupported_form' / 'permission_denied' / 'content_protected' 明确拒绝；
    'unknown_delivered' 实际送达但只回「未知」；'unknown_lost' 没送达也只回「未知」。
    raise_after / raise_before 让整次 forward 调用抛异常（送达后或送达前）。
    """

    def __init__(self, channel: Channel):
        self.channel = channel
        self.forward_plan: dict[tuple, list[str]] = {}
        self.resend_plan: dict[tuple, list[str]] = {}
        self.raise_before: BaseException | None = None
        self.raise_after: BaseException | None = None
        self.answer_count: int | None = None
        self.lookup_error: BaseException | None = None
        self.forward_calls: list[tuple[str, list[SourceRef]]] = []
        self.resend_calls: list[tuple[str, SourceRef]] = []
        self.lookup_calls: list[tuple[str, SourceRef, str]] = []

    def _one(self, plan: dict, ref: SourceRef, how: str) -> Sent:
        step = plan.get(_key(ref), ['sent'])
        step = step.pop(0) if len(step) > 1 else step[0]
        if step == 'sent':
            return Sent('sent', self.channel.deliver(ref, how))
        if step == 'unknown_delivered':
            self.channel.deliver(ref, how)
            return Sent('unknown', error='超时')
        if step == 'unknown_lost':
            return Sent('unknown', error='超时')
        return Sent(step, error=f'脚本：{step}')

    async def forward(self, account: str, refs: Sequence[SourceRef]) -> Sequence[Sent]:
        self.forward_calls.append((account, list(refs)))
        if self.raise_before is not None:
            exc, self.raise_before = self.raise_before, None
            raise exc
        answers = [self._one(self.forward_plan, ref, 'forward') for ref in refs]
        if self.raise_after is not None:
            exc, self.raise_after = self.raise_after, None
            raise exc
        if self.answer_count is not None:
            answers = answers[:self.answer_count]
        return answers

    async def resend(self, account: str, ref: SourceRef, media: Media) -> Sent:
        self.resend_calls.append((account, ref))
        return self._one(self.resend_plan, ref, 'resend')

    async def lookup(self, account: str, ref: SourceRef, receipt: Receipt) -> Lookup:
        self.lookup_calls.append((account, ref, receipt.key))
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.channel.find(ref)


class FakeBot:
    def __init__(self, channel: Channel):
        self.channel = channel
        self.plan: dict[tuple, list[str]] = {}
        self.copy_calls: list[BotRef] = []
        self.lookup_calls: list[BotRef] = []

    async def copy(self, bot: BotRef) -> Sent:
        self.copy_calls.append(bot)
        step = self.plan.get(_key(bot), ['sent'])
        step = step.pop(0) if len(step) > 1 else step[0]
        if step == 'sent':
            return Sent('sent', self.channel.deliver(bot, 'copy'))
        if step == 'unknown_delivered':
            self.channel.deliver(bot, 'copy')
            return Sent('unknown', error='超时')
        if step == 'unknown_lost':
            return Sent('unknown', error='超时')
        return Sent(step, error=f'脚本：{step}')

    async def lookup(self, bot: BotRef, receipt: Receipt) -> Lookup:
        self.lookup_calls.append(bot)
        return self.channel.find(bot)


def _clear(conn) -> None:
    conn.execute('DELETE FROM intake_receipts')
    conn.execute('DELETE FROM intake_bot_messages')
    conn.execute('DELETE FROM intake_assets')


@pytest.fixture(params=['memory', pytest.param('pg', marks=pytest.mark.skipif(
    not DSN, reason='未设置 WVB_TEST_DATABASE_URL：PostgreSQL 存储用例未实跑'))])
def store(request):
    if request.param == 'memory':
        yield MemoryIntakeStore()
        return
    from app.db import connect
    from app.migrate import migrate
    migrate(DSN)
    with connect(DSN) as conn:
        _clear(conn)
        yield PgIntakeStore(conn)
        _clear(conn)


@dataclass
class Rig:
    store: object
    channel: Channel
    source: FakeSource
    bot: FakeBot
    service: IntakeService


@pytest.fixture
def rig(store) -> Rig:
    channel = Channel()
    source, bot = FakeSource(channel), FakeBot(channel)
    return Rig(store, channel, source, bot, IntakeService(store, relay_chat_id=RELAY, source=source, bot=bot))


def count(store, table: str) -> int:
    """素材 / 回执行数，两种存储同一种问法。"""
    if isinstance(store, MemoryIntakeStore):
        return store.asset_count if table == 'intake_assets' else store.receipt_count
    return store.conn.execute(f'SELECT count(*) AS n FROM {table}').fetchone()['n']
