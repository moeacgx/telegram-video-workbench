"""收片：授权来源历史、Bot 私聊、中转频道三入口的统一素材与回执登记。

接入只需要这几个名字；HTTP 路由与真实 Telethon 客户端由共享入口另行接入（本包不改 app/main.py）。
"""
from __future__ import annotations

from ..topics import Source, is_ordinary_group
from .memory import MemoryIntakeStore
from .model import (
    Album, Asset, BotMessage, BotRef, Decision, Lookup, Media, NewAsset, Outcome, Receipt, Registered, RelayEvent,
    Sent, SourceMessage, SourcePolicy, SourceRef, Status, chat_aliases, decide, dm_key, forward_key, relay_key,
    resend_key, same_chat_identity,
)
from .service import BatchYield, IntakeService, IntakeUnavailable, NotAuthorized, Result
from .store import IntakeConflict, IntakeStore, PgIntakeStore
from .transport import BotTransport, SourceTransport, classify, failed


def policy_for(source: Source, *, topic_id: int | None = None) -> SourcePolicy:
    """由服务端来源配置（app.topics.Source，WVB_SOURCES）得到采集授权。

    是否允许下载补发取自来源配置的 allowCopy，缺省为不允许；内容保护和权限拒绝在任何配置下都不补发。
    chat_id 统一成 Telethon 的正整数原始 ID（配置里写 Bot API 的 -100… 形式也可以）。
    """
    return SourcePolicy(chat_id=raw_chat_id(source.peer), allow_copy_media=source.allow_copy_media,
                        account=source.account, kind=source.kind, topic_id=topic_id,
                        ordinary_group=is_ordinary_group(source))


def raw_chat_id(peer: int) -> int:
    """Telethon/Bot API 标记：-1001234567890→1234567890；普通群 -42→42；正数原样返回。"""
    if peer >= 0:
        return peer
    if peer <= -1_000_000_000_001:
        return -peer - 1_000_000_000_000
    return -peer


__all__ = [
    'Album', 'Asset', 'BatchYield', 'BotMessage', 'BotRef', 'BotTransport', 'Decision', 'IntakeConflict', 'IntakeService',
    'IntakeStore', 'IntakeUnavailable', 'Lookup', 'Media', 'MemoryIntakeStore', 'NewAsset', 'NotAuthorized',
    'Outcome', 'PgIntakeStore', 'Receipt', 'Registered', 'RelayEvent', 'Result', 'Sent', 'SourceMessage',
    'SourcePolicy', 'SourceRef', 'SourceTransport', 'Status', 'classify', 'decide', 'dm_key', 'failed',
    'chat_aliases', 'forward_key', 'policy_for', 'raw_chat_id', 'relay_key', 'resend_key', 'same_chat_identity',
]
