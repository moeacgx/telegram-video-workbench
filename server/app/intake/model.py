"""收片入口的领域模型：素材身份、相册位置、投递回执，以及「先转发、必要时补发」的判定。

这一层是纯计算：不连数据库，不碰 Telegram。每条判定都能离线断言，接入真实传输时也不改这里。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal

# 素材最早由哪个入口登记。它是「谁先看见」，不是素材身份。
Origin = Literal['source', 'bot_dm', 'relay', 'merged']
# 一条回执属于哪一次投递尝试。
Lane = Literal['forward', 'resend', 'dm', 'relay', 'titlecopy']
MediaKind = Literal['video', 'photo', 'document']
# 传输适配器对一次投递的回答。四类失败分开记，不合并成「失败」。
Outcome = Literal['sent', 'unsupported_form', 'permission_denied', 'content_protected', 'unknown']
# 回执在库里的状态：投递前先落 pending，结果回来再结案。
Status = Literal[
    'pending', 'sent', 'unsupported_form', 'permission_denied', 'content_protected', 'unknown', 'absent']
Decision = Literal['done', 'resend', 'stop_permission', 'stop_protected', 'stop_unsupported', 'reconcile']
SourceKind = Literal['channel', 'group']

ORIGINS: tuple[str, ...] = ('source', 'bot_dm', 'relay', 'merged')
LANES: tuple[str, ...] = ('forward', 'resend', 'dm', 'relay', 'titlecopy')
OUTCOMES: tuple[str, ...] = ('sent', 'unsupported_form', 'permission_denied', 'content_protected', 'unknown')
STATUSES: tuple[str, ...] = ('pending',) + OUTCOMES + ('absent',)


def _positive(name: str, value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f'{name} 必须是正整数，收到 {value!r}')


@dataclass(frozen=True)
class Album:
    """相册分组和成员顺序。采集时可带稳定排序键，读回时 index 为已登记成员的相对位置。"""

    group_id: int
    index: int
    size: int | None = None

    def __post_init__(self) -> None:
        if type(self.group_id) is not int or not -(2**63) <= self.group_id < 2**63 or self.group_id == 0:
            raise ValueError('相册组 ID 须为非零的 Telegram long')
        _positive('相册成员序号', self.index)
        if self.size is not None:
            _positive('相册成员数', self.size)
            if self.size < self.index:
                raise ValueError(f'相册成员数 {self.size} 小于序号 {self.index}')


@dataclass(frozen=True)
class SourceRef:
    """来源消息的稳定身份；topic_id 是论坛群话题根消息 ID，只用于定位，不参与去重。"""

    chat_id: int
    message_id: int
    topic_id: int | None = None
    account: str | None = None

    def __post_init__(self) -> None:
        _positive('来源群 ID', self.chat_id)
        _positive('来源消息 ID', self.message_id)
        if self.topic_id is not None:
            _positive('话题 ID', self.topic_id)
        if self.account is not None and (not isinstance(self.account, str) or not self.account):
            raise ValueError('来源账号须为非空字符串')


def chat_aliases(chat_id: int) -> tuple[int, ...]:
    """Legacy prefix-stripped ordinary-group ids stored in old copy tickets."""
    values = [int(chat_id)]
    text = str(chat_id)
    if text.startswith('100') and len(text) > 3:
        values.append(int(text[3:]))
    return tuple(values)


def same_chat_identity(left: int, right: int, account: str | None = None) -> bool:
    if left == right:
        return True
    if not account:
        return False
    return right in chat_aliases(left) or left in chat_aliases(right)


@dataclass(frozen=True)
class BotRef:
    """私聊收件身份：Bot 自己、私聊 ID、消息 ID。三者一起才唯一。"""

    bot_id: int
    chat_id: int
    message_id: int

    def __post_init__(self) -> None:
        _positive('Bot ID', self.bot_id)
        _positive('私聊 ID', self.chat_id)
        _positive('私聊消息 ID', self.message_id)


Carry = SourceRef | BotRef


@dataclass(frozen=True)
class Media:
    """一条素材的媒体信息。file_name 只用于显示，绝不参与身份判断。"""

    kind: MediaKind
    file_name: str | None = None
    size_bytes: int | None = None
    duration_ms: int | None = None
    caption: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in ('video', 'photo', 'document'):
            raise ValueError(f'不认识的媒体类型 {self.kind!r}：只接受 video、photo 或 document')
        if self.file_name is not None and not 1 <= len(self.file_name) <= 300:
            raise ValueError('文件名长度须在 1..300 之间')
        for name, value in (('文件大小', self.size_bytes), ('时长', self.duration_ms)):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ValueError(f'{name}必须是非负整数，收到 {value!r}')


@dataclass(frozen=True)
class SourcePolicy:
    """已授权来源的采集授权。来自服务端配置，收片服务只认这里，不自己读账号或凭据。"""

    chat_id: int
    allow_copy_media: bool
    account: str | None = None
    kind: SourceKind = 'channel'
    topic_id: int | None = None
    ordinary_group: bool = False

    def __post_init__(self) -> None:
        _positive('来源群 ID', self.chat_id)
        if self.kind not in ('channel', 'group'):
            raise ValueError(f'不认识的来源类型 {self.kind!r}')
        if self.topic_id is not None:
            _positive('话题 ID', self.topic_id)
            if self.kind != 'group':
                raise ValueError('只有论坛群才有话题，频道不能带话题')


@dataclass(frozen=True)
class SourceMessage:
    """从授权来源历史里读到的一条消息。"""

    ref: SourceRef
    media: Media
    album: Album | None = None


@dataclass(frozen=True)
class BotMessage:
    """发到 Bot 私聊的一条消息。origin 是客户端声明的来源，可为空；为空就不与别处合并。"""

    bot: BotRef
    media: Media
    origin: SourceRef | None = None


@dataclass(frozen=True)
class RelayEvent:
    """在中转频道里观察到的一条消息。carries 指它承载的是哪个已知来源（可为空）。"""

    chat_id: int
    message_id: int
    media: Media
    carries: Carry | None = None
    album: Album | None = None

    def __post_init__(self) -> None:
        _positive('中转频道 ID', self.chat_id)
        _positive('中转消息 ID', self.message_id)


@dataclass(frozen=True)
class Sent:
    """传输适配器对一次投递的回答。

    outcome=sent 必须带真实消息 ID：相册每个成员各自一条，不从首条 ID 推算。
    结果未知时只给出可核对的句柄（ticket），不代表已送达。
    """

    outcome: Outcome
    message_id: int | None = None
    error: str | None = None
    ticket: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in OUTCOMES:
            raise ValueError(f'不认识的投递结果 {self.outcome!r}')
        if self.outcome == 'sent':
            if self.message_id is None:
                raise ValueError('已送达的结果必须带中转消息 ID')
        elif self.message_id is not None:
            raise ValueError(f'{self.outcome} 不能带消息 ID：那不是一条已送达的消息')
        if self.outcome == 'unknown' and self.ticket is not None and not self.ticket.strip():
            raise ValueError('核对句柄不能是空字符串')


@dataclass(frozen=True)
class Lookup:
    """核对一次未知投递的结果。found 时必须给出它真实落在哪条消息。"""

    found: bool
    message_id: int | None = None

    def __post_init__(self) -> None:
        if self.found and self.message_id is None:
            raise ValueError('核对到已送达时必须给出中转消息 ID')
        if not self.found and self.message_id is not None:
            raise ValueError('核对未送达时不能给出消息 ID')


@dataclass(frozen=True)
class Asset:
    """登记下来的素材。id 是工作台内的稳定素材 ID。"""

    id: uuid.UUID
    origin: Origin
    media: Media
    ref: SourceRef | None = None
    bot: BotRef | None = None
    album: Album | None = None
    trashed: bool = False
    generation: int = 0
    source_conflict: bool = False


@dataclass(frozen=True)
class Receipt:
    """一次投递尝试的回执。key 由入口和稳定标识算出，重复事件算出的 key 相同。"""

    id: uuid.UUID
    asset_id: uuid.UUID
    lane: Lane
    key: str
    status: Status
    relay: tuple[int, int] | None = None
    error: str | None = None
    ticket: str | None = None
    attempt_started: bool = False

    @property
    def done(self) -> bool:
        """已经结案（不会再自己变）。"""
        return self.status not in ('pending', 'unknown')

    @property
    def unstarted_forward(self) -> bool:
        return (self.lane == 'forward' and self.status == 'unknown' and not self.attempt_started
                and self.ticket is None and self.relay is None)

    @property
    def needs_reconcile(self) -> bool:
        return self.status == 'unknown'


@dataclass(frozen=True)
class NewAsset:
    """要登记的一条素材（尚未写入）。"""

    origin: Origin
    media: Media
    ref: SourceRef | None = None
    bot: BotRef | None = None
    album: Album | None = None

    def __post_init__(self) -> None:
        if self.origin not in ORIGINS:
            raise ValueError(f'不认识的入口 {self.origin!r}')
        if self.origin == 'source' and self.ref is None:
            raise ValueError('来源采集必须带来源消息身份')
        if self.album is not None and self.ref is None:
            raise ValueError('相册位置只对来源消息有意义')


@dataclass(frozen=True)
class Registered:
    """登记结果。fresh 为真表示这次真的开出了一条新回执，也只有这时才应该发起投递。"""

    asset: Asset
    receipt: Receipt
    created: bool
    fresh: bool


# ---- 稳定标识去重键 -------------------------------------------------------------------
# 键的形式与 migrations/0003_intake.sql 里的 CHECK 一致：前缀 + 2..4 段数字 + 可选车道后缀。

def forward_key(ref: SourceRef, generation: int = 0) -> str:
    account = ''
    if ref.account:
        digits = ref.account.split(':', 1)[-1]
        if not digits.isascii() or not digits.isdecimal():
            raise ValueError('来源账号格式无效')
        account = f':{int(digits)}'
    suffix = f':{generation}' if generation else ''
    prefix = 'srcacct' if ref.account else 'src'
    return f'{prefix}:{ref.chat_id}:{ref.message_id}{account}{suffix}:fwd'


def resend_key(ref: SourceRef, generation: int = 0) -> str:
    account = ''
    if ref.account:
        digits = ref.account.split(':', 1)[-1]
        if not digits.isascii() or not digits.isdecimal():
            raise ValueError('来源账号格式无效')
        account = f':{int(digits)}'
    suffix = f':{generation}' if generation else ''
    prefix = 'srcacct' if ref.account else 'src'
    return f'{prefix}:{ref.chat_id}:{ref.message_id}{account}{suffix}:resend'


def dm_key(bot: BotRef) -> str:
    return f'bot:{bot.bot_id}:{bot.chat_id}:{bot.message_id}'


def relay_key(chat_id: int, message_id: int) -> str:
    return f'relay:{chat_id}:{message_id}'


# ---- 转发优先，必要时补发 --------------------------------------------------------------

def decide(outcome: Outcome, *, allow_copy_media: bool, already_resent: bool = False) -> Decision:
    """一次投递结果之后的唯一处置。

    - 送达：结束。
    - 这种发送形式不被支持：只有来源允许复制媒体、且还没补发过，才下载补发。
    - 权限拒绝、内容保护：各自记录，不换手段重试（换手段绕过限制是不允许的）。
    - 结果未知：先核对回执，不直接重发。
    """
    if outcome not in OUTCOMES:
        raise ValueError(f'不认识的投递结果 {outcome!r}')
    if outcome == 'sent':
        return 'done'
    if outcome == 'unknown':
        return 'reconcile'
    if outcome == 'permission_denied':
        return 'stop_permission'
    if outcome == 'content_protected':
        return 'stop_protected'
    # outcome == 'unsupported_form'
    if not allow_copy_media or already_resent:
        return 'stop_unsupported'
    return 'resend'
