"""可注入的传输适配器协议。收片服务只通过这两个协议接触 Telegram。

- SourceTransport：用授权用户账号读来源、发送独立副本、下载补发、核对回执。account 由来源授权决定。
- BotTransport：Bot 把私聊里的消息复制进中转频道、核对回执。它不接收也不需要任何来源账号。

适配器把每次投递翻译成 model.Sent。发送请求已发出但没拿到明确答复（超时、断线、进程被杀）时，
适配器可以直接抛异常，服务会把它记为 unknown，绝不当作失败去重发。
"""
from __future__ import annotations

from typing import Protocol, Sequence

from .model import BotRef, Lookup, Media, Outcome, Receipt, Sent, SourceRef


class SourceTransport(Protocol):
    async def prepare_forward(self, account: str, refs: Sequence[SourceRef]) -> dict[SourceRef, str]:
        """实际传输先校验可复制媒体，返回逐成员 ticket，服务在原子预留事务内持久化后才能发送。

        服务仍兼容不需要预备 ticket 的离线适配器。该步骤只读取来源，不发送消息。
        """

    async def forward(self, account: str, refs: Sequence[SourceRef]) -> Sequence[Sent]:
        """发送独立可编辑副本到中转频道。refs 是同一来源的一组消息（相册成员按序号排好）；
        返回与 refs 一一对应的结果，每个成员各自的真实消息 ID。"""

    async def resend(self, account: str, ref: SourceRef, media: Media) -> Sent:
        """下载原片、缓存并补发到中转频道。只在来源允许复制媒体时才会被调用。"""

    async def resend_batch(self, account: str, members: Sequence[tuple[SourceRef, Media]]) -> Sequence[Sent]:
        """仅补发本次所选的同一原相册成员，按原序一组发送并逐条返回回执。"""

    async def lookup(self, account: str, ref: SourceRef, receipt: Receipt) -> Lookup:
        """按持久化 ticket 和媒体身份核对独立副本，旧无 ticket 回执保留转发头核对。"""


class BotTransport(Protocol):
    async def copy(self, bot: BotRef) -> Sent:
        """把私聊里的这条消息复制进中转频道。"""

    async def lookup(self, bot: BotRef, receipt: Receipt) -> Lookup:
        """核对一次结果未知的复制是否已到达中转频道。"""


# ---- Telethon 错误归类 ------------------------------------------------------------------
# 名称来自 telethon.errors（项目固定 telethon==1.42.0，与 TGClone 同版本）。
# 只归类「请求被明确拒绝」的错误；其余异常一律按结果未知处理，先核对再说。

PERMISSION_ERRORS = frozenset({
    'ChannelPrivateError', 'ChatAdminRequiredError', 'ChatWriteForbiddenError', 'UserBannedInChannelError',
    'ChatSendMediaForbiddenError', 'ChatGuestSendForbiddenError',
})
PROTECTED_ERRORS = frozenset({'ChatForwardsRestrictedError'})
# 消息本身不存在（MessageIdInvalidError）不是「发送形式不支持」，不在此列，不会触发下载补发。
UNSUPPORTED_FORM_ERRORS = frozenset({'MediaInvalidError', 'MediaEmptyError', 'GroupedMediaInvalidError'})


def classify(exc: BaseException) -> Outcome:
    """把一次投递抛出的异常归成四类之一。认不出的都算 unknown：宁可先核对，不盲目重发。"""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & PROTECTED_ERRORS:
        return 'content_protected'
    if names & PERMISSION_ERRORS:
        return 'permission_denied'
    if names & UNSUPPORTED_FORM_ERRORS:
        return 'unsupported_form'
    return 'unknown'


def failed(exc: BaseException) -> Sent:
    """把异常翻成一条结果，带上可读原因。"""
    outcome = classify(exc)
    return Sent(outcome=outcome, error=f'{type(exc).__name__}: {exc}'[:500])
