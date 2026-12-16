import asyncio
import os
import signal
from contextlib import asynccontextmanager

from telethon import errors, types, utils

from ..session_crypto import SessionCipher, SessionDataError, SessionKeyError
from ..sessions import load_session, save_session
from ..playback_trace import record


class AccountUnavailable(RuntimeError):
    pass


class AccountLoginRequired(AccountUnavailable):
    pass


SESSION_INVALID_ERRORS = (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError)


class AccountBusy(RuntimeError):
    pass


class SourceDenied(PermissionError):
    pass


SOURCE_READ_DENIED = (errors.ChannelPrivateError, errors.ChannelInvalidError, errors.ChatAdminRequiredError,
                      errors.ChatForbiddenError, errors.PeerIdInvalidError, errors.UserNotParticipantError,
                      errors.UserBannedInChannelError)


def user_id(account):
    if not isinstance(account, str) or not account.startswith('user:'):
        return None
    value = account[5:]
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or value.startswith('0'):
        return None
    telegram_id = int(value)
    return telegram_id if telegram_id < 2**63 else None


def enabled():
    from ..telegram_application import get
    return get().enabled


async def relay_peer(tg, marked_id):
    try:
        return await tg.get_input_entity(marked_id)
    except ValueError:
        await tg.get_dialogs()
        return await tg.get_input_entity(marked_id)


def client(session='', *, auto_reconnect=True):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    from ..telegram_application import get
    application=get()
    api_id,api_hash=application.api_id,application.api_hash
    if not enabled() or not api_id.isdecimal() or not int(api_id) or not api_hash:
        raise ValueError('Telegram not configured')
    return TelegramClient(StringSession(session), int(api_id), api_hash, auto_reconnect=auto_reconnect,
                          flood_sleep_threshold=0, request_retries=0)


def lock_session(conn, account):
    # 连接关闭后自动释放 PostgreSQL 会话锁。
    lock = 'wvb-telegram-session:' + account
    if not conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked', (lock,)).fetchone()['locked']:
        record('busy')
        raise AccountBusy('Telegram 账号正在执行其他操作，请稍后重试。')
    record('acquired')


@asynccontextmanager
async def authorized_user(db, account):
    telegram_id = user_id(account)
    if telegram_id is None:
        raise AccountUnavailable('来源需要绑定已登录的 Telegram 用户账号。')
    with db() as conn:
        # 话题 API 和采集进程共享会话；同一账号只维持一个活动连接。
        lock_session(conn, account)
        saved=conn.execute('SELECT updated_at FROM account_sessions WHERE account_key=%s',(account,)).fetchone()
        saved_at=saved['updated_at'] if saved else None

        def observe(status):
            # A late observation of an older session must not overwrite a new login.
            conn.execute('UPDATE account_sessions SET session_status=%s,session_checked_at=now() '
                         'WHERE account_key=%s AND updated_at=%s',(status,account,saved_at))

        try:
            session = load_session(conn, SessionCipher.from_env(), 'user', telegram_id)
            if not session:
                raise AccountUnavailable('该来源绑定的 Telegram 账号尚未登录。')
            tg = client(session)
        except (SessionDataError, SessionKeyError, ValueError):
            raise AccountUnavailable('Telegram 会话无法读取，请检查配置或重新登录。') from None
        try:
            await asyncio.wait_for(tg.connect(), 15)
            me = await asyncio.wait_for(tg.get_me(), 15)
            if not me or me.bot or me.id != telegram_id:
                observe('invalid')
                raise AccountLoginRequired('该来源绑定的 Telegram 用户会话无效，请重新登录。')
            observe('authorized')
            yield tg
        except SESSION_INVALID_ERRORS:
            observe('invalid')
            raise AccountLoginRequired('Telegram 用户会话已失效，请重新登录。') from None
        finally:
            await tg.disconnect()


@asynccontextmanager
async def authorized_bot(db, token, telegram_id, *, before_connect=None):
    with db() as conn:
        lock_session(conn, f'bot:{telegram_id}')
        cipher = SessionCipher.from_env()
        session = load_session(conn, cipher, 'bot', telegram_id)
        # Bot 的更新断线期间无法依赖历史补读，交由外层重连并记录缺口。
        tg = client(session or '', auto_reconnect=False)
        if before_connect is not None:
            before_connect(tg)
        try:
            await asyncio.wait_for(tg.start(bot_token=token), 30)
            me = await tg.get_me()
            if not me or not me.bot or me.id != telegram_id:
                raise AccountUnavailable('Bot 会话与配置的账号不一致。')
            new_session = tg.session.save()
            if new_session != session:
                save_session(conn, cipher, 'bot', telegram_id, new_session)
            yield tg
        finally:
            await tg.disconnect()


async def resolve_source(tg, source):
    peer = types.PeerChannel(source.peer) if source.peer > 0 and (source.kind == 'channel' or source.forum) else source.peer
    try:
        try:
            entity = await tg.get_entity(peer)
        except ValueError:
            # StringSession 不缓存实体，先填充对话里的访问哈希，再重试指定来源。
            await tg.get_dialogs()
            entity = await tg.get_entity(peer)
    except (ValueError, *SOURCE_READ_DENIED) as exc:
        raise SourceDenied('当前 Telegram 账号不在指定来源或没有读取权限。') from exc
    if getattr(entity, 'left', False) or isinstance(entity, (types.ChatForbidden, types.ChannelForbidden, types.PeerUser, types.User)):
        raise SourceDenied('当前 Telegram 账号不在指定来源或没有读取权限。')
    if isinstance(entity, (types.Chat, types.Channel)):
        channel = isinstance(entity, types.Channel) and bool(entity.broadcast)
        if channel != (source.kind == 'channel'):
            raise SourceDenied('来源类型与 Telegram 返回的聊天不一致。')
    return entity


def source_topic(source, message):
    if not source.can_have_topics:
        return None
    reply = getattr(message, 'reply_to', None)
    if not reply or not getattr(reply, 'forum_topic', False):
        return 1
    return reply.reply_to_top_id or reply.reply_to_msg_id or 1


def forwarded_source(message):
    from ..intake import SourceRef, raw_chat_id

    head = getattr(message, 'fwd_from', None)
    if head and isinstance(head.from_id, (types.PeerChannel, types.PeerChat)) and head.channel_post:
        return SourceRef(raw_chat_id(utils.get_peer_id(head.from_id)), head.channel_post)
    return None


def stop_event():
    event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, event.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: event.set())
    return event


async def idle(stop):
    print('Telegram not configured', flush=True)
    await stop.wait()
