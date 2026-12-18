import asyncio
import os
import secrets
import stat
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import asdict
from functools import partial
from pathlib import Path

import psycopg
from fastapi import FastAPI
from telethon import errors, events, types, utils
from telethon.extensions import BinaryReader

from .asset_titles import PgAssetTitles, TitleWorkflow
from .config import Settings
from .db import connect
from .intake import IntakeConflict, PgIntakeStore, Sent, raw_chat_id
from .session_crypto import SessionDataError, SessionKeyError
from .telegram.asset_title_bot import TitleBot, read_title_policy
from .telegram.inbox import PgInbox, relay_payload
from .telegram.bot_original import original_router
from .telegram.original_access import UPSTREAM_TIMEOUT, bot_failure, read_telegram, translate_failures
from .telegram.originals import original_target, relay_channel, require_distinct_relay, resolve_relay
from .telegram.protection import TIMED_MEDIA, inbox_rejection, media_rejection, timed_media
from .telegram.runtime import AccountBusy, AccountUnavailable, authorized_bot, enabled, forwarded_source, idle, relay_peer, stop_event, user_id
from .telegram.transports import failure
from .telegram.worker_api import media_for, report_worker_ready, wait_for_worker_auth, worker_token
from .telegram.source_copies import media_identity
from .topics import SourceRegistry, load_sources
from .telegram_sources_api import SourceStore


def record_update(inbox, event, bot_id, senders, relay):
    if event.is_private and not event.out and event.sender_id in senders:
        media = media_for(event.message)
        rejection = media_rejection(event.message, getattr(event, 'chat', None))
        if rejection and (media is not None or getattr(event.message, 'media', None)):
            payload = {'relay': relay, 'rejection': rejection}
            if media is not None:
                payload['media'] = {'kind': media.kind}
            inbox.receive('dm', bot_id, event.chat_id, event.id, payload)
            return
        if media is None:
            return
        origin = forwarded_source(event.message)
        payload = {'media': asdict(media), 'origin': asdict(origin) if origin else None, 'relay': relay}
        try:
            reference = bytes(utils.get_input_media(event.message.media))
        except (TypeError, ValueError):
            reference = None
        inbox.receive('dm', bot_id, event.chat_id, event.id, payload, document_id=media_identity(event.message),
                      media_ref=reference)
    elif event.is_channel and event.chat_id == relay:
        payload = relay_payload(event.message, media_for(event.message), forwarded_source(event.message),
                                peer=getattr(event, 'chat', None), own_bot_id=bot_id if event.out else None)
        if payload is not None:
            inbox.receive('relay', 0, relay, event.id, payload)


async def deliver_dm(inbox, tg, row, senders, relay):
    if row['chat_id'] not in senders or row['payload']['relay'] != relay:
        inbox.finish(row, 'queued', '私聊或中转配置已变更，等待恢复原授权。')
        return
    if inbox_rejection(row['payload']):
        inbox.prepare_dm(row, None)
        return
    try:
        with BinaryReader(bytes(row['media_ref'])) as reader:
            reference = reader.tgread_object()
        if not isinstance(reference, (types.InputMediaDocument, types.InputMediaPhoto)) or reference.id.id != row['document_id']:
            raise ValueError
    except (TypeError, AttributeError, ValueError, EOFError, errors.TypeNotFoundError):
        inbox.finish(row, 'needs_resubmit', '该收件缺少可用的媒体引用，请重发原消息。')
        return
    # 旧队列可能已序列化 Telegram 在媒体引用中保留的自毁时间。
    if timed_media(reference):
        inbox.prepare_dm(row, None, rejection=TIMED_MEDIA)
        return
    # 对中转实体的解析可安全重试，直到开始发送前才占用投递回执。
    peer = await relay_peer(tg, relay)
    marker = 'wvbbot' + secrets.token_hex(16)
    receipt_id = inbox.prepare_dm(row, marker)
    if receipt_id is None:
        return
    try:
        caption = (row['payload']['media'].get('caption') or '')[:800]
        message = await tg.send_file(peer, reference, caption=f'{caption}\n{marker}', parse_mode=None)
        sent = Sent('sent', message.id)
    except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError, errors.FileReferenceEmptyError,
            errors.FilerefUpgradeNeededError):
        inbox.expired_dm(row, receipt_id)
        return
    except errors.FloodWaitError as exc:
        inbox.retry_dm(row, receipt_id, min(2**31 - 1, max(30, exc.seconds)))
        return
    except Exception as exc:
        sent = failure(exc)
    inbox.settle_dm(row, receipt_id, sent)


async def run(stop):
    try:
        from .telegram_application import get
        relay = relay_channel(int(get().relay))
        senders = {int(item) for item in os.getenv('WVB_TELEGRAM_BOT_SENDERS', '').split(',')}
        from .telegram_bot_settings import current as bot_config
        selected=bot_config.get()
        token = selected.token if selected is not None else os.getenv('WVB_TELEGRAM_BOT_TOKEN', '')
        bot_id = user_id(f"user:{token.partition(':')[0]}") if ':' in token else None
        if not enabled() or not bot_id or min(senders) <= 0:
            raise ValueError
        url = Settings.from_env().database_url
        registry = SourceRegistry(load_sources())
    except (ValueError, RuntimeError):
        return await idle(stop)
    if not await wait_for_worker_auth(stop, 'bot'):
        return await idle(stop)

    def connection():
        return closing(connect(url))

    while not stop.is_set():
        try:
            def callback(tg):
                listen(tg, stop, bot_id, senders, relay, connection)

            async with authorized_bot(connection, token, bot_id, before_connect=callback) as tg:
                async with original_socket(os.getenv('WVB_TELEGRAM_BOT_SOCKET'), tg, bot_id, connection, registry, relay):
                    pulse = asyncio.create_task(bot_presence(tg, stop))
                    try:
                        await drain_inbox(tg, stop, bot_id, senders, relay, connection)
                    finally:
                        pulse.cancel()
                        with suppress(asyncio.CancelledError):
                            await pulse
        except (AccountUnavailable, SessionDataError, SessionKeyError, ValueError) as exc:
            print(f'Telegram Bot：{type(exc).__name__}', flush=True)
            return await idle(stop)
        except (AccountBusy, psycopg.Error, OSError, errors.RPCError) as exc:
            print(f'Telegram Bot：{type(exc).__name__}', flush=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 10)


async def bot_presence(tg, stop):
    while not stop.is_set() and tg.is_connected():
        await report_worker_ready('bot')
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 20)


def original_app(tg, bot_id, connection, registry, relay, *, refresh_sources=None):
    app = FastAPI(openapi_url=None)
    slots = asyncio.Semaphore(8)

    def lookup(asset_id):
        if refresh_sources:
            registry.refresh(refresh_sources())
        with connection() as conn:
            row = conn.execute('SELECT verified FROM telegram_original_jobs WHERE asset_id = %s', (asset_id,)).fetchone()
            verified = row['verified'] if row else None
            return original_target(PgIntakeStore(conn), registry, raw_chat_id(relay), asset_id,
                                   verified=verified), verified

    async def load_target(asset_id):
        try:
            return await asyncio.to_thread(lookup, asset_id)
        except psycopg.Error as exc:
            raise bot_failure('upstream') from exc

    @asynccontextmanager
    async def active_bot():
        if not tg.is_connected():
            raise bot_failure('offline')
        if slots.locked():
            raise bot_failure('busy', retry_after=1)
        async with slots:
            yield tg

    def open_media(target, verified, *, offset, blocks):
        return read_telegram(relay, target, verified, 'bot', active_bot, offset=offset, blocks=blocks)

    async def permissions():
        with translate_failures(True):
            async with asyncio.timeout(UPSTREAM_TIMEOUT), active_bot() as bot:
                require_distinct_relay(registry, raw_chat_id(relay))
                peer = await resolve_relay(bot, relay, bot=True)
                rights = peer.admin_rights
                return {'id': str(bot_id), 'canPost': bool(peer.creator or (rights and rights.post_messages)),
                        'canEditOthers': bool(peer.creator or (rights and rights.edit_messages))}

    app.include_router(original_router(load_target, open_media, permissions))
    return app


@asynccontextmanager
async def original_socket(path, tg, bot_id, connection, registry, relay):
    if not path:
        yield
        return
    socket = Path(path)
    try:
        parent = socket.parent.stat(follow_symlinks=False)
        if (os.name != 'posix' or not socket.is_absolute() or not stat.S_ISDIR(parent.st_mode) or
                parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700):
            raise ValueError
    except (OSError, ValueError):
        print('Bot 原片套接字需要由运行用户持有的专用 0700 目录。', flush=True)
        yield
        return
    from uvicorn import Config, Server

    config = Config(original_app(tg, bot_id, connection, registry, relay, refresh_sources=SourceStore(connection).all), uds=path, lifespan='off',
                    proxy_headers=False, access_log=False, timeout_graceful_shutdown=3)
    server = Server(config)
    config.load()
    server.lifespan = config.lifespan_class(config)
    # 由 Bot 主进程负责信号，在现有 Telegram 事件循环内启动和关闭 Unix 套接字。
    try:
        await server.startup()
    except (OSError, SystemExit):
        print('Bot 原片套接字无法监听。', flush=True)
        yield
        return
    identity = None
    try:
        identity = socket.stat(follow_symlinks=False)
        yield
    finally:
        await server.shutdown()
        with suppress(FileNotFoundError):
            current = socket.stat(follow_symlinks=False)
            if (identity and stat.S_ISSOCK(current.st_mode) and
                    (identity.st_dev, identity.st_ino) == (current.st_dev, current.st_ino)):
                socket.unlink()


def listen(tg, stop, bot_id, senders, relay, connection):
    async def handler(event):
        delay = 1
        while not stop.is_set():
            try:
                with connection() as conn:
                    record_update(PgInbox(conn), event, bot_id, senders, relay)
                return
            except (psycopg.Error, OSError) as exc:
                print(f'Telegram 收件暂存：{type(exc).__name__}', flush=True)
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), delay)
                delay = min(30, delay * 2)

    tg.add_event_handler(handler, events.NewMessage())


async def drain_inbox(tg, stop, bot_id, senders, relay, connection):
    opening = True
    while not stop.is_set() and tg.is_connected():
        try:
            with connection() as conn:
                inbox = PgInbox(conn)
                inbox.bot_progress(bot_id, opening=opening)
                titles = PgAssetTitles(conn)
                title_flow = TitleWorkflow(titles, inbox.store)
                raw_relay = utils.resolve_id(relay)[0]
                title_flow.recover(bot_id, raw_relay)
                opening = False
                inbox.store.mark_old_bot_deliveries_unknown(bot_id)
                inbox.drain_relay(relay)
                title_bot = TitleBot(title_flow, tg, bot_id, relay,
                                     policy=partial(read_title_policy, token=worker_token('bot')))
                for asset_id in titles.ready(raw_relay):
                    if not stop.is_set() and tg.is_connected():
                        try:
                            await title_bot.process(asset_id)
                        except (psycopg.Error, IntakeConflict, OSError) as exc:
                            print(f'Telegram 标题同步：{type(exc).__name__}', flush=True)
                            title_flow.recover(bot_id, raw_relay)
                for row in inbox.ready('dm', bot_id):
                    if stop.is_set() or not tg.is_connected():
                        break
                    inbox.bot_progress(bot_id)
                    try:
                        async with asyncio.timeout(20):
                            await deliver_dm(inbox, tg, row, senders, relay)
                    except (TimeoutError, ValueError, errors.RPCError, OSError) as exc:
                        inbox.finish(row, 'queued', f'等待重试：{type(exc).__name__}')
        except (psycopg.Error, OSError) as exc:
            print(f'Telegram Bot 收件处理：{type(exc).__name__}', flush=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 3)


async def main():
    from .telegram_application import supervise
    await supervise(run,stop_event(),role='bot')


if __name__ == '__main__':
    asyncio.run(main())
