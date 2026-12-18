import asyncio
import os
from datetime import datetime
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, replace

import psycopg
from telethon import errors, utils

from .assets_api import CacheDirLocator
from .config import Settings
from .db import connect
from .intake import Album, IntakeConflict, IntakeService, PgIntakeStore, SourceMessage, SourceRef, forward_key, policy_for, raw_chat_id, resend_key
from .intake.store import collection_key
from .media_preview.original import OriginalEvidenceConflict, expected_original
from .media_preview.retention import ORIGINAL_CACHE_BYTES, cache_quota
from .telegram.inbox import PgInbox, relay_payload
from .telegram.bot_original import BotOriginalClient
from .telegram.jobs import ACCOUNT_LEASE_SECONDS, PgOriginalJobs, PgTelegramJobs, RECHECK_SECONDS
from .telegram.original_access import ChannelFailure, OriginalAccess, PgChannelChoice
from .telegram.originals import (
    CacheBusy, CacheRejected, LeaseLost, allowed_source_chats, cache_original, configured_account, original_target, relay_channel,
)
from .telegram.protection import media_rejection
from .telegram.runtime import (
    AccountBusy, AccountUnavailable, SOURCE_READ_DENIED, SourceDenied, authorized_user, enabled, forwarded_source,
    idle, relay_peer, resolve_source, source_topic, stop_event, user_id,
)
from .telegram.transports import TelethonSourceTransport
from .telegram.worker_api import call, media_for, report_worker_ready, wait_for_worker_auth
from .telegram.source_copies import media_identity
from .telegram.history import ALBUM_TAIL_LIMIT
from .topics import Source, SourceRegistry, load_sources
from .telegram_sources_api import SourceStore

MAX_ORIGINAL_ATTEMPTS = 5


async def collect_job(store, tg, relay, task, *, checkpoint=None):
    snapshot = dict(task['source'])
    scope = snapshot.pop('intake_scope', None) or {}
    plan = snapshot.pop('recollect', None) or {}
    copies = {int(k): v for k, v in plan.get('copies', {}).items()}
    source = Source(**snapshot)
    policy = policy_for(source)
    transport = TelethonSourceTransport(tg, relay, policy.account)
    peer = await resolve_source(tg, source)
    marked = utils.get_peer_id(peer)
    if raw_chat_id(marked) != policy.chat_id or (source.peer < 0 and source.peer != marked):
        raise SourceDenied('来源聊天与采集授权不符。')
    transport.peers[policy.chat_id] = peer
    transport.source = source
    # 中转频道同样用标记后的频道 ID 解析，避免把正整数当成用户。
    transport.relay = await relay_peer(tg, relay_channel(relay))
    if utils.get_peer_id(transport.relay) != relay_channel(relay):
        raise SourceDenied('中转聊天与配置频道不符。')

    service = IntakeService(store, relay_chat_id=raw_chat_id(relay), source=transport,
                            recover_pending=True, resend_marker=transport.prepare_resend)
    ids = sorted(set(task['ids']))

    def previous(ref):
        if ref.message_id in copies:
            return store.receipt(forward_key(ref, copies[ref.message_id]['generation']))
        if isinstance(store, PgIntakeStore):
            return store.current_delivery(ref)
        return store.receipt(resend_key(ref)) or store.receipt(forward_key(ref))

    results = {item['messageId']: item for item in task.get('results', [])}
    if task.get('paused'):
        # Removal fenced a fully recorded batch. Never re-enter collect/claim,
        # even if an unrelated sibling later resolves to absent.
        for mid in ids:
            item = results[mid]
            if mid in task['paused'] or item['status'] not in ('pending', 'unknown'):
                continue
            receipt = previous(SourceRef(policy.chat_id, mid))
            if receipt and str(receipt.id) == item.get('receipt') and receipt.attempt_started:
                receipt = await service.reconcile(receipt.key, policy=policy)
                item.update(status=receipt.status, error=receipt.error)
        return [results[mid] for mid in ids]
    messages = await tg.get_messages(peer, ids=ids)
    by_id = {message.id: message for message in messages if message and message.chat_id == marked}
    album_captions = {}
    for message in sorted(by_id.values(), key=lambda item: item.id):
        group = getattr(message, 'grouped_id', None)
        if group and (message.raw_text or '').strip():
            album_captions.setdefault(group, message.raw_text)
    for message in by_id.values():
        group = getattr(message, 'grouped_id', None)
        if not group or group in album_captions:
            continue
        album_captions[group] = None
        siblings = []
        async for sibling in tg.iter_messages(peer, min_id=max(0, message.id-ALBUM_TAIL_LIMIT-1),
                                              max_id=message.id+ALBUM_TAIL_LIMIT+1, limit=2*ALBUM_TAIL_LIMIT+1):
            if (getattr(sibling, 'grouped_id', None) == group
                    and source_topic(source, sibling) == source_topic(source, message)
                    and (sibling.raw_text or '').strip()):
                siblings.append(sibling)
        if siblings:
            album_captions[group] = min(siblings, key=lambda item: item.id).raw_text
    available, rejected = [], {}
    for message_id in ids:
        message = by_id.get(message_id)
        if message and getattr(message, 'media', None) and (rejection := media_rejection(message, peer)):
            rejected[message_id] = rejection
            continue
        media = media_for(message) if message else None
        if media is None or media.kind not in ('video', 'photo'):
            continue
        if caption := album_captions.get(getattr(message, 'grouped_id', None)):
            media = replace(media, caption=caption)
        ref = SourceRef(policy.chat_id, message_id, source_topic(source, message))
        if source.topic_id and source.topic_id!='all' and str(ref.topic_id)!=source.topic_id:
            rejected[message_id]='消息不属于已绑定的话题。'
            continue
        if ((scope.get('topic') and ref.topic_id != scope['topic'])
                or (scope.get('first') and message_id < scope['first'])
                or (scope.get('last') and message_id > scope['last'])
                or (scope.get('start') and message.date < datetime.fromisoformat(scope['start']))
                or (scope.get('end') and message.date > datetime.fromisoformat(scope['end']))):
            rejected[message_id] = '消息不属于本次已应用的采集范围。'
            continue
        # 消息 ID 是同一来源内稳定的成员排序键，选片、交叠或重启都不改变顺序。
        album = Album(message.grouped_id, message_id) if message.grouped_id else None
        transport.source_media[ref] = (media_identity(message), message.grouped_id)
        available.append(SourceMessage(ref, media, album))

    # 已登记的消息即使从来源消失，也从数据库恢复其元数据和回执。
    def record_receipt(message_id, receipt):
        results[message_id] = {'messageId': message_id, 'status': receipt.status, 'receipt': str(receipt.id),
                               'error': receipt.error}
        if receipt.unstarted_forward:
            # Preparation failed or a partial album was held before any network send.
            # Keep the receipt as evidence, but don't schedule a pointless readback.
            results[message_id]['status'] = 'skipped'
            results[message_id]['error'] = receipt.error or '未开始发送，请重新选择。'

    seen = {item.ref.message_id for item in available}
    for message_id in ids:
        if message_id in seen:
            continue
        ref = SourceRef(policy.chat_id, message_id)
        receipt = previous(ref)
        if receipt and (receipt.status == 'unknown' or (receipt.status == 'pending' and receipt.attempt_started)):
            receipt = await service.reconcile(receipt.key, policy=policy)
        # 保留已送达和在途回执，避免把新的保护标志当作未送达证据。
        if receipt and receipt.status in ('sent', 'unknown', 'content_protected', 'permission_denied') and not receipt.unstarted_forward:
            record_receipt(message_id, receipt)
        elif message_id in rejected:
            results[message_id] = {'messageId': message_id, 'status': 'content_protected', 'error': rejected[message_id]}
        elif receipt and (receipt.attempt_started or receipt.status != 'pending'):
            record_receipt(message_id, receipt)
        elif results.get(message_id, {}).get('status') == 'content_protected':
            continue
        else:
            results[message_id] = {'messageId': message_id, 'status': 'missing_media'}

    def record(item):
        record_receipt(item.asset.ref.message_id, item.receipt)
        if checkpoint is not None:
            checkpoint([results[value] for value in ids if value in results])

    if rejected and checkpoint is not None:
        checkpoint([results[value] for value in ids if value in results])
    # Never forward the remaining members of a selection with an unavailable
    # member. Its trusted album identity cannot be established safely.
    if len(available) != len(ids):
        for message in available:
            receipt = previous(message.ref)
            # A missing sibling must not erase the persisted per-member receipt on retry.
            if receipt and (receipt.status in ('sent', 'unknown') or receipt.attempt_started):
                record_receipt(message.ref.message_id, receipt)
            else:
                results[message.ref.message_id] = {'messageId': message.ref.message_id, 'status': 'missing_media',
                                                 'error': '本次选择含不可用成员，未拆开发送，请重新读取并选择。'}
    else:
        await service.collect(policy, available, on_result=record, copies=copies)
    return [results[message_id] for message_id in ids]


async def run_with_lease(operation, renew, stop=None):
    async def heartbeat():
        while True:
            await asyncio.sleep(20)
            await renew()

    running, monitor = asyncio.create_task(operation()), asyncio.create_task(heartbeat())
    shutdown = asyncio.create_task(stop.wait()) if stop is not None else None
    tasks = (running, monitor, shutdown) if shutdown is not None else (running, monitor)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if monitor.done():
            monitor.result()
        if shutdown is not None and shutdown.done() and not running.done():
            raise InterruptedError('工作进程停止。')
        return running.result()
    finally:
        for pending in tasks:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def work_one(connection, relay, task, *, stop=None):
    lease = {'id': task['id'], 'lease': task['lease']}

    async def process():
        async with authorized_user(connection, task['source']['account']) as tg:
            # 打开连接后先确认租约，再允许登记并发起外部投递。
            await call('renew', lease)
            with connection() as conn:
                jobs = PgTelegramJobs(conn)
                # Dedicated work connection: session locks span Telegram I/O, including
                # the window after a lease expires. Closing the connection releases them.
                chat = raw_chat_id(task['source']['peer'])
                keys = [collection_key(chat, mid) for mid in sorted(set(task['ids']) - set(task.get('paused', [])))]
                conn.execute('SELECT pg_advisory_lock_shared(hashtextextended(k,0)) FROM unnest(%s::text[]) AS keys(k)',
                             (keys,))

                def require_lease():
                    if not jobs.renew(lease['id'], lease['lease']):
                        raise RuntimeError('收片领取令牌失效或已过期。')
                    plan = task['source'].get('recollect')
                    if plan:
                        from .telegram.recollection import source_revision
                        from fastapi import HTTPException
                        source = Source(**{k:v for k,v in task['source'].items() if k not in ('recollect','intake_scope')})
                        try:
                            revision = source_revision(conn, source)
                        except HTTPException as exc:
                            raise SourceDenied(exc.detail) from exc
                        app = conn.execute('SELECT revision FROM telegram_application WHERE singleton').fetchone()
                        if (revision != plan['sourceRevision'] or app['revision'] != plan['applicationRevision']
                                or relay_channel(int(plan['relay'])) != relay):
                            raise SourceDenied('重采的来源或中转配置已改变，已停止。')

                def checkpoint(results):
                    if not jobs.checkpoint(lease['id'], lease['lease'], results):
                        raise RuntimeError('收片领取令牌失效或已过期。')

                require_lease()
                return await collect_job(PgIntakeStore(conn, before_delivery=require_lease), tg, relay, task,
                                         checkpoint=checkpoint)

    async def renew():
        await call('renew', lease)

    try:
        outcome = {'results': await run_with_lease(process, renew, stop)}
    except (AccountUnavailable, SourceDenied, IntakeConflict) as exc:
        outcome = {'error': str(exc)}
    except SOURCE_READ_DENIED:
        outcome = {'error': '该账号目前没有读取来源的权限。'}
    except AccountBusy as exc:
        outcome = {'error': str(exc), 'retryable': True}
    except errors.FloodWaitError as exc:
        outcome = {'error': f'Telegram 限流，请等待 {exc.seconds} 秒。', 'retryable': True,
                   'retryAfter': max(RECHECK_SECONDS, exc.seconds)}
    except Exception as exc:
        outcome = {'error': type(exc).__name__, 'retryable': True}
    await call('finish', {**lease, **outcome})


async def reconcile_relay(connection, relay, account, *, open_user=authorized_user):
    with connection() as conn:
        inbox = PgInbox(conn)
        lock = conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked',
                            (f'wvb-telegram-relay-scan:{relay}',)).fetchone()
        if not lock['locked']:
            return
        progress = inbox.relay_due(relay)
        if progress is not None:
            try:
                async with asyncio.timeout(25), open_user(connection, account) as tg:
                    peer = await relay_peer(tg, relay)
                    last_id = progress['last_message_id']
                    pending, scanned = [], 0
                    async for message in tg.iter_messages(peer, min_id=last_id, reverse=True, limit=100):
                        if message.id <= last_id:
                            continue
                        last_id = message.id
                        scanned += 1
                        payload = relay_payload(message, media_for(message), forwarded_source(message))
                        if payload is not None:
                            pending.append((last_id, payload))
                    inbox.relay_page(relay, pending, last_id)
                    inbox.relay_retry(relay, 0 if scanned == 100 else 60)
            except errors.FloodWaitError as exc:
                inbox.relay_retry(relay, min(2**31 - 1, max(60, exc.seconds)), 'Telegram 中转历史读取限流。')
            except (ValueError, *SOURCE_READ_DENIED):
                inbox.relay_retry(relay, 60, '配置的用户账号没有读取中转历史的权限。')
            except (AccountBusy, AccountUnavailable) as exc:
                inbox.relay_retry(relay, 60, str(exc))
            except (errors.RPCError, OSError, TimeoutError) as exc:
                inbox.relay_retry(relay, 60, f'中转核对暂时失败：{type(exc).__name__}')
        inbox.drain_relay(relay)


async def work_original(jobs, job, relay, registry, access, choice, cache, *, store, stop=None, fill=cache_original):
    def require_lease():
        if not jobs.renew(job):
            raise LeaseLost('原片任务领取令牌已过期。')

    async def renew():
        require_lease()

    def save(verified):
        if not jobs.verify(job, verified):
            raise LeaseLost('原片任务领取令牌已过期。')

    async def process():
        verified = job['verified']
        asset_id = job['asset_id']
        frozen = jobs.frozen_identity(asset_id)
        expected_original(verified, frozen)
        target = original_target(store, registry, raw_chat_id(relay), asset_id, verified=verified)

        @contextmanager
        def guard(current):
            with jobs.promotion_lock(asset_id) as locked:
                if not locked:
                    raise CacheBusy('原片引用正在更新，请稍后重试。')
                if jobs.frozen_identity(asset_id) != frozen:
                    raise CacheBusy('原片冻结证据已更新，请重新核验恢复。')
                expected_original(current, frozen)
                yield

        async def download(open_media):
            require_lease()
            await fill(cache, open_media, relay, target, verified, save, check_lease=require_lease,
                       frozen=frozen, guard=guard,
                       progress=lambda downloaded, size, speed: jobs.progress(job, downloaded, size, speed))

        await access.cache(access.candidates(choice, target), relay, target, verified, download)

    state, error, delay = 'ready', None, RECHECK_SECONDS
    try:
        if not jobs.lock_asset(job['asset_id']):
            jobs.finish(job, 'queued', '该素材正在由另一领取者处理。')
            return
        await run_with_lease(process, renew, stop)
    except LeaseLost:
        return
    except (SourceDenied, CacheRejected, LookupError, OriginalEvidenceConflict) as exc:
        state, error = 'failed', str(exc)
    except ChannelFailure as exc:
        retry = exc.code in ('busy', 'limited') or (exc.code == 'upstream' and job['attempts'] < MAX_ORIGINAL_ATTEMPTS)
        state, error = ('queued' if retry else 'failed'), str(exc)
        delay = max(delay, exc.retry_after or 0)
    except (CacheBusy, InterruptedError) as exc:
        state, error = 'queued', str(exc)
    except OSError as exc:
        state = 'failed' if job['attempts'] >= MAX_ORIGINAL_ATTEMPTS else 'queued'
        error = f'原片下载中断（{type(exc).__name__}）。'
    jobs.finish(job, state, error, delay)


async def run(stop):
    try:
        from .telegram_application import get
        relay = relay_channel(int(get().relay))
        account = get().relay_account
        if not enabled():
            raise ValueError
        settings = Settings.from_env()
        registry = SourceRegistry(load_sources())
    except (ValueError, RuntimeError):
        return await idle(stop)

    def connection():
        return closing(connect(settings.database_url))

    cache = (CacheDirLocator(settings.media_cache_dir,
                            max_cache_bytes=cache_quota('WVB_ORIGINAL_CACHE_MAX_BYTES', ORIGINAL_CACHE_BYTES))
             if settings.media_cache_dir else None)
    relay_id = raw_chat_id(relay)
    source_accounts = sorted({source.account for source in registry.all() if user_id(source.account)})
    accounts = sorted({value for value in (account, *source_accounts) if value is not None})
    if not await wait_for_worker_auth(stop, 'agent'):
        return await idle(stop)
    running = set(source_accounts)

    async def advertise():
        while not stop.is_set():
            try:
                registry.refresh(SourceStore(connection).all())
                configured = [asdict(source) for source in registry.all() if user_id(source.account)]
                for row in configured:
                    if row['account'] not in running:
                        running.add(row['account'])
                        accounts.append(row['account'])
                        if row['account'] != account:
                            workers.create_task(run_source(stop, connection, relay, row['account']))
                with connection() as conn:
                    jobs = PgTelegramJobs(conn)
                    jobs.advertise(accounts)
                    jobs.fail_unrouted(configured)
                await report_worker_ready('agent')
            except (OSError, psycopg.Error) as exc:
                print(f'Telegram Agent 路由：{type(exc).__name__}', flush=True)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), ACCOUNT_LEASE_SECONDS / 4)

    async with asyncio.TaskGroup() as workers:
        workers.create_task(advertise())
        for source_account in source_accounts:
            if source_account != account:
                workers.create_task(run_source(stop, connection, relay, source_account))
        if account is not None or cache is not None:
            bot = BotOriginalClient(os.getenv('WVB_TELEGRAM_BOT_SOCKET'))
            access = OriginalAccess(connection, account, bot.open if bot.socket else None)
            workers.create_task(run_primary(stop, connection, relay, account, account is not None,
                                            registry, cache, relay_id, sorted(allowed_source_chats(registry)), access))


async def run_source(stop, connection, relay, account):
    while not stop.is_set():
        try:
            task = await call('claim', {'account': account})
            if task:
                await work_one(connection, relay, task, stop=stop)
                continue
        except (OSError, psycopg.Error) as exc:
            print(f'Telegram 采集：{type(exc).__name__}', flush=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 5)


async def run_primary(stop, connection, relay, account, collect, registry, cache, relay_id, allowed_chats, access):
    while not stop.is_set():
        try:
            if account is not None:
                await reconcile_relay(connection, relay, account)
            task = await call('claim', {'account': account}) if collect and not stop.is_set() else None
            if task:
                await work_one(connection, relay, task, stop=stop)
            if cache is not None and not stop.is_set():
                with connection() as conn:
                    jobs = PgOriginalJobs(conn)
                    choice = PgChannelChoice(conn).get()
                    original = jobs.claim(relay_id, sorted(allowed_source_chats(registry)))
                    if original:
                        await work_original(jobs, original, relay, registry, access, choice, cache,
                                            store=PgIntakeStore(conn), stop=stop)
                        continue
            if task:
                continue
        except (OSError, psycopg.Error) as exc:
            print(f'Telegram Agent：{type(exc).__name__}', flush=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 5)


async def main():
    from .telegram_application import supervise
    await supervise(run,stop_event())


if __name__ == '__main__':
    asyncio.run(main())
