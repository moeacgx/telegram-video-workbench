"""解析原片通道并使用经授权的中转消息读取媒体。"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator
from telethon import errors

from .originals import CacheRejected, ProtectedOriginal, RelayLocatorMissing, download_original, preview_document
from .runtime import (AccountBusy, AccountLoginRequired, AccountUnavailable, SESSION_INVALID_ERRORS,
                      SOURCE_READ_DENIED, SourceDenied, authorized_user, user_id)

BLOCK_SIZE = 64 * 1024
UPSTREAM_TIMEOUT = 20


class ChannelChoice(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['auto', 'user', 'bot'] = 'auto'
    account: str | None = None

    @model_validator(mode='after')
    def validate_account(self):
        if (self.mode == 'user' and user_id(self.account) is None) or (self.mode != 'user' and self.account is not None):
            raise ValueError('只有指定用户账号时才能填写账号，且必须填写有效的 Telegram 用户 ID。')
        return self


class PgChannelChoice:
    def __init__(self, conn):
        self.conn = conn

    def get(self):
        row = self.conn.execute('SELECT mode, account FROM telegram_original_channel WHERE singleton').fetchone()
        return ChannelChoice(**row) if row else ChannelChoice()

    def save(self, choice):
        self.conn.execute(
            'INSERT INTO telegram_original_channel (mode, account) VALUES (%s, %s) '
            'ON CONFLICT (singleton) DO UPDATE SET mode = excluded.mode, account = excluded.account',
            (choice.mode, choice.account))


@dataclass(frozen=True, slots=True)
class MediaIdentity:
    document_id: int
    size: int
    mime: str
    channel: str

    def same_document(self, other):
        return (self.document_id, self.size, self.mime) == (other.document_id, other.size, other.mime)


class ChannelFailure(RuntimeError):
    def __init__(self, code, message, *, retry_after=None, account_busy=False):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.account_busy = account_busy


BOT_FAILURES = {
    'offline': 'Bot 原片读取进程未就绪，请检查部署和 Bot 登录状态。',
    'locator': 'Bot 无法定位已确认的中转消息，请检查中转回执和频道定位。',
    'permission': 'Bot 没有读取该中转频道或视频的权限。',
    'unsupported': 'Telegram 当前不允许 Bot 使用该消息或媒体读取方法。',
    'file': 'Telegram 拒绝了 Bot 的媒体引用、文件范围或当前文件读取方式。',
    'cdn': '该视频需要 Telegram CDN，当前 MTProto Bot 不支持读取其 CDN 文件。',
    'busy': 'Bot 原片读取正忙，请稍后重试。',
    'limited': 'Bot 读取被 Telegram 限流，请稍后重试。',
    'upstream': 'Bot 读取原片中断，请稍后重试。',
    'changed': 'Bot 读回的视频与登记的中转原片不符。',
}


def bot_failure(code, *, retry_after=None):
    if code == 'protected':
        return ProtectedOriginal('中转视频受内容保护或定时销毁限制。')
    if code not in BOT_FAILURES:
        code = 'upstream'
    return ChannelFailure(code, BOT_FAILURES[code], retry_after=retry_after)


def classify_read_failure(exc, bot):
    failure = bot_failure if bot else lambda code, **kw: ChannelFailure(code, {
        'offline': '指定的 Telegram 用户账号暂不可用，请检查账号登录状态和连接设置。',
        'locator': '用户账号无法定位已确认的中转消息。',
        'permission': '用户账号没有读取该中转频道或视频的权限。',
        'busy': 'Telegram 账号正在执行其他操作，请稍后重试。',
        'limited': '用户账号读取被 Telegram 限流，请稍后重试。',
        'upstream': '用户账号读取原片中断，请稍后重试。',
        'changed': '用户账号读回的视频与登记的中转原片不符。',
    }[code], **kw)
    if isinstance(exc, (errors.BotMethodInvalidError, errors.UserBotInvalidError, errors.FromMessageBotDisabledError)) and bot:
        return failure('unsupported')
    if bot and isinstance(exc, ValueError) and str(exc).startswith('FileCdnRedirect'):
        return failure('cdn')
    if isinstance(exc, (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError,
                        errors.FileReferenceEmptyError, errors.FilerefUpgradeNeededError, errors.FileIdInvalidError,
                        errors.FilePartSizeInvalidError, errors.FilePartLengthInvalidError, errors.FilePartTooBigError,
                        errors.OffsetInvalidError, errors.LimitInvalidError)) and bot:
        return failure('file')
    if isinstance(exc, (RelayLocatorMissing, errors.ChannelInvalidError, errors.MessageIdInvalidError, LookupError)):
        return failure('locator')
    if not bot and isinstance(exc, (AccountLoginRequired, *SESSION_INVALID_ERRORS)):
        return ChannelFailure('offline', 'Telegram 用户会话已失效或身份不符，请到「账号管理」重新登录原绑定账号。')
    if isinstance(exc, (SourceDenied, *SOURCE_READ_DENIED, errors.ForbiddenError, errors.UnauthorizedError)):
        return failure('permission') if bot else ChannelFailure('permission', str(exc) if isinstance(exc, SourceDenied)
                                                                else '当前 Telegram 账号没有读取该中转视频的权限。')
    if isinstance(exc, AccountBusy):
        return failure('busy', retry_after=1) if bot else failure('busy', retry_after=1, account_busy=True)
    if isinstance(exc, AccountUnavailable):
        return failure('offline')
    if isinstance(exc, errors.FloodWaitError):
        return failure('limited', retry_after=min(2**31 - 1, max(1, exc.seconds)))
    if isinstance(exc, CacheRejected):
        return failure('changed') if bot else exc
    return failure('upstream')


@contextmanager
def translate_failures(bot, account=None, db=None):
    try:
        yield
    except (ProtectedOriginal, ChannelFailure):
        raise
    except (AccountBusy, AccountUnavailable, SourceDenied, CacheRejected, LookupError,
            ValueError, errors.RPCError, OSError) as exc:
        if isinstance(exc, errors.FloodWaitError) and account and account != 'bot':
            from .listen import record_flood_wait
            record_flood_wait(account, exc.seconds, db=db)
        converted = classify_read_failure(exc, bot)
        if converted is exc:
            raise
        raise converted from exc


@asynccontextmanager
async def read_telegram(relay, target, verified, channel, open_account, *, offset=None, blocks=None, db=None):
    if target.asset.media.kind != 'video':
        raise CacheRejected('只有已登记的视频可以预览。')
    bot = channel == 'bot'
    async with AsyncExitStack() as stack:
        with translate_failures(bot, channel, db):
            async with asyncio.timeout(UPSTREAM_TIMEOUT):
                tg = await stack.enter_async_context(open_account())
                if target.source is not None and channel != target.source_account:
                    raise SourceDenied('来源预览账号与采集绑定不符。')
                document = await preview_document(tg, relay, target, bot=bot)
            document_id = getattr(document, 'id', None)
            if type(document_id) is not int or not document_id:
                raise CacheRejected('中转视频缺少有效的文档标识。')
            if verified is not None and (document.size != verified.get('size', document.size) or
                                         verified.get('document_id', document_id) != document_id):
                raise CacheRejected('中转视频与已核验原片不符。')
            media = MediaIdentity(document_id, document.size, (document.mime_type or '').lower(), channel)
            chunks = None
            if offset is not None and offset < media.size:
                chunks = await stack.enter_async_context(
                    aclosing(_read_chunks(tg, document, offset, blocks, bot, channel, db)))
        yield media, chunks


async def _read_chunks(tg, document, offset, blocks, bot, channel=None, db=None):
    options = dict(offset=offset, chunk_size=BLOCK_SIZE, request_size=BLOCK_SIZE)
    remaining = document.size - offset
    if blocks is not None:
        options['limit'] = blocks
        remaining = min(remaining, blocks * BLOCK_SIZE)
    with translate_failures(bot, channel, db):
        async with download_original(tg, document, **options) as chunks:
            iterator = aiter(chunks)
            while remaining > 0:
                async with asyncio.timeout(UPSTREAM_TIMEOUT):
                    chunk = await anext(iterator, b'')
                if len(chunk) != min(remaining, BLOCK_SIZE):
                    raise ChannelFailure('file', 'Telegram 返回的分块大小与登记原片不符。')
                remaining -= len(chunk)
                yield chunk


class OriginalAccess:
    def __init__(self, db, default_account, open_bot=None, *, open_user=authorized_user):
        self.db, self.default_account = db, default_account
        self.open_user, self.open_bot = open_user, open_bot

    def candidates(self, choice, target):
        if target.source is not None:
            if choice.mode == 'bot' or (choice.mode == 'user' and choice.account != target.source_account):
                raise SourceDenied('中转未确认，当前读取通道与采集账号不符，无法预览来源。')
            channels = (target.source_account,)
        elif choice.mode == 'user':
            channels = (choice.account,)
        elif choice.mode == 'bot':
            channels = ('bot',)
        else:
            accounts = tuple(dict.fromkeys(channel for channel in
                                           (self.default_account, target.source_account) if channel))
            channels = ('bot', *accounts) if self.open_bot else (*accounts, 'bot')
        channels = tuple(dict.fromkeys(channel for channel in channels if channel))
        return channels

    def _split_channels(self, channels):
        available, blocked = [], []
        for channel in channels:
            delay = self._flood_remaining(channel)
            if delay > 0:
                blocked.append(delay)
            else:
                available.append(channel)
        return tuple(available), blocked

    @staticmethod
    def _limited(blocked):
        if not blocked:
            return None
        return ChannelFailure('limited', '原片通道账号正在等待 Telegram 限流恢复。',
                              retry_after=max(1, int(min(blocked)) + 1))

    def _flood_remaining(self, channel: str) -> float:
        if not channel or channel == 'bot':
            return 0.0
        from .listen import flood_wait_remaining
        return flood_wait_remaining(channel, db=self.db)

    def _open(self, channel, relay, target, verified, offset, blocks):
        if channel != 'bot':
            return read_telegram(relay, target, verified, channel, lambda: self.open_user(self.db, channel),
                                 offset=offset, blocks=blocks, db=self.db)
        if self.open_bot is None:
            raise bot_failure('offline')
        return self.open_bot(target, verified, offset=offset, blocks=blocks)

    async def metadata(self, channels, relay, target, verified):
        failures = []
        available, blocked = self._split_channels(channels)
        for index, channel in enumerate(available):
            try:
                async with self._open(channel, relay, target, verified, None, None) as (media, _):
                    return media, available[index:]
            except ChannelFailure as exc:
                failures.append(exc)
        if limited := self._limited(blocked):
            failures.append(limited)
        raise _failure_summary(failures)

    async def cache(self, channels, relay, target, verified, fill):
        failures = []
        available, blocked = self._split_channels(channels)
        for channel in available:
            try:
                return await fill(lambda: self._open(channel, relay, target, verified, 0, None))
            except ChannelFailure as exc:
                failures.append(exc)
        if limited := self._limited(blocked):
            failures.append(limited)
        raise _failure_summary(failures)

    @asynccontextmanager
    async def stream(self, channels, relay, target, verified, expected, offset, blocks, prepare):
        failures = []
        available, blocked = self._split_channels(channels)
        # 先从元数据已通过核验的通道读取，失败时仅在响应开始前尝试同一文档的替代通道。
        for channel in available:
            started = False
            try:
                async with self._open(channel, relay, target, verified, offset, blocks) as (media, chunks):
                    if not expected.same_document(media):
                        raise CacheRejected('中转视频已变更，请重新加载预览。')
                    reader = await prepare(chunks)
                    started = True
                    yield reader
                    return
            except ChannelFailure as exc:
                if started:
                    raise
                failures.append(exc)
        if limited := self._limited(blocked):
            failures.append(limited)
        raise _failure_summary(failures)


def _failure_summary(failures):
    if len(failures) == 1:
        return failures[0]
    codes = ('busy', 'limited', 'upstream', 'permission', 'locator', 'changed', 'file', 'cdn', 'unsupported', 'offline')
    reference = next(failure for code in codes for failure in failures if failure.code == code)
    return ChannelFailure(reference.code, '可用通道读取失败。' + ' '.join(dict.fromkeys(map(str, failures))),
                          retry_after=reference.retry_after,
                          account_busy=reference.account_busy and not any(f.code == 'limited' for f in failures))
