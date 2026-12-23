import asyncio
import os
import time
from datetime import datetime
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, replace

import psycopg
from telethon import errors, utils

from .assets_api import CacheDirLocator
from .config import Settings
from .db import connect
from .intake import Album, BatchYield, IntakeConflict, IntakeService, PgIntakeStore, SourceMessage, SourceRef, forward_key, policy_for, raw_chat_id, resend_key
from .intake.store import delivery_key
from .media_preview.original import OriginalEvidenceConflict, expected_original
from .media_preview.retention import ORIGINAL_CACHE_BYTES, cache_quota
from .telegram.inbox import PgInbox, relay_payload
from .telegram.bot_original import BotOriginalClient
from .telegram.jobs import ACCOUNT_LEASE_SECONDS, PgOriginalJobs, PgTelegramJobs, RECHECK_SECONDS, renew_claimable
from .telegram.original_access import ChannelFailure, OriginalAccess, PgChannelChoice
from .telegram.originals import (
    CacheBusy, CacheRejected, LeaseLost, allowed_source_chats, cache_original, configured_account, original_target, relay_channel,
)
from .telegram.protection import media_rejection
from .telegram.runtime import (
    AccountBusy, AccountLoginRequired, AccountUnavailable, SOURCE_READ_DENIED, SourceDenied, authorized_user, enabled, forwarded_source,
    idle, relay_peer, resolve_source, source_topic, stop_event, user_id, ReusableUserSession,
)
from .telegram.transports import TelethonSourceTransport
from .telegram.worker_api import call, media_for, report_worker_ready, wait_for_worker_auth
from .telegram.source_copies import media_identity
from .telegram.history import ALBUM_TAIL_LIMIT
from .telegram.listen import (
    flood_wait_remaining, listen_interval, poll_account as poll_listen, record_flood_wait,
    verify_source_forum,
)
from .topics import Source, SourceRegistry, load_sources
from .telegram_sources_api import SourceStore

MAX_ORIGINAL_ATTEMPTS = 5


async def collect_job(store, tg, relay, task, *, checkpoint=None):
    snapshot = dict(task['source'])
    scope = snapshot.pop('intake_scope', None) or {}
    plan = snapshot.pop('recollect', None) or {}
    snapshot.pop('auto_listen', None)
    snapshot.pop('listen_group_epoch', None)
    snapshot.pop('listen_topic_epoch', None)
    listen_topic = int(snapshot.pop('listen_topic', 0) or 0)
    copies = {int(k): v for k, v in plan.get('copies', {}).items()}
    source = Source(**snapshot)
    policy = policy_for(source)
    ref_account = policy.account if policy.ordinary_group else None
    transport = TelethonSourceTransport(tg, relay, policy.account)
    peer = await resolve_source(tg, source)
    verify_source_forum(peer, source)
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

    def previous_many(refs):
        refs = list(refs)
        if not refs:
            return {}
        if not isinstance(store, PgIntakeStore):
            return {ref.message_id: previous(ref) for ref in refs}
        plain = [ref for ref in refs if ref.message_id not in copies]
        current = store.current_deliveries(plain) if plain else {}
        copy_keys = {
            ref.message_id: forward_key(ref, int(copies[ref.message_id]['generation']))
            for ref in refs if ref.message_id in copies
        }
        copy_receipts = store.receipts_by_keys(copy_keys.values()) if copy_keys else {}
        return {
            ref.message_id: (
                copy_receipts.get(copy_keys[ref.message_id])
                if ref.message_id in copies else
                current.get((ref.chat_id, ref.message_id, ref.account or ''))
            )
            for ref in refs
        }

    results = {item['messageId']: item for item in task.get('results', [])}
    if task.get('paused'):
        # Removal fenced a fully recorded batch. Never re-enter collect/claim,
        # even if an unrelated sibling later resolves to absent.
        pending_ids = [message_id for message_id in ids
                       if message_id not in task['paused']
                       and results.get(message_id, {}).get('status') in ('pending', 'unknown')]
        priors = previous_many(SourceRef(policy.chat_id, message_id, account=ref_account)
                               for message_id in pending_ids)
        for mid in ids:
            item = results[mid]
            if mid in task['paused'] or item['status'] not in ('pending', 'unknown'):
                continue
            receipt = priors.get(mid)
            if receipt and str(receipt.id) == item.get('receipt') and receipt.attempt_started:
                receipt = await service.reconcile(receipt.key, policy=policy)
                item.update(status=receipt.status, error=receipt.error)
        return [results[mid] for mid in ids]
    terminal = {'sent'}
    kept = {message_id: results[message_id] for message_id in ids
            if isinstance(results.get(message_id), dict)
            and results[message_id].get('status') in terminal}
    settled_unknown = {
        message_id for message_id in ids
        if isinstance(results.get(message_id), dict)
        and results[message_id].get('status') in ('pending', 'unknown')
        and results[message_id].get('segmentSettled')
    }
    active_ids = [message_id for message_id in ids
                  if message_id not in kept and message_id not in settled_unknown]
    if not active_ids:
        return [results[message_id] for message_id in ids]
    all_active_ids = list(active_ids)
    album_groups = {}
    lookup_groups = getattr(store, 'album_groups', None)
    if lookup_groups is not None:
        album_groups = lookup_groups(policy.chat_id, ref_account or '', ids)
    window = all_active_ids[:100]
    pending_groups = {album_groups[mid] for mid in window
                      if album_groups.get(mid) is not None}
    read_ids = set(window)
    for mid in ids:
        if album_groups.get(mid) in pending_groups:
            read_ids.add(mid)

    async def read_messages(batch):
        return await tg.get_messages(peer, ids=sorted(batch)) if batch else []

    messages = await read_messages(read_ids)
    boundary = max(read_ids)
    boundary_message = next((message for message in messages
                             if message is not None and message.id == boundary), None)
    boundary_group = getattr(boundary_message, 'grouped_id', None) if boundary_message else None
    if boundary_group and any(mid not in read_ids for mid in all_active_ids):
        extra = [mid for mid in all_active_ids if mid not in read_ids][:9]
        if extra:
            extra_messages = await read_messages(extra)
            members = {
                message.id for message in extra_messages
                if message is not None
                and getattr(message, 'grouped_id', None) == boundary_group
            }
            read_ids.update(members)
            messages.extend(message for message in extra_messages
                            if message is not None and message.id in members)
    found_groups = {getattr(message, 'grouped_id', None) for message in messages
                    if message is not None and getattr(message, 'grouped_id', None)}
    expanded = {mid for mid in all_active_ids if mid not in read_ids
                and album_groups.get(mid) in found_groups}
    if expanded:
        read_ids.update(expanded)
        messages.extend(await read_messages(expanded))
    remaining_after_window = any(mid not in read_ids for mid in all_active_ids)
    active_ids = [message_id for message_id in ids if message_id in read_ids]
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
    for message_id in active_ids:
        message = by_id.get(message_id)
        if message and getattr(message, 'media', None) and (rejection := media_rejection(message, peer)):
            rejected[message_id] = rejection
            continue
        media = media_for(message) if message else None
        if media is None or media.kind not in ('video', 'photo'):
            continue
        if caption := album_captions.get(getattr(message, 'grouped_id', None)):
            media = replace(media, caption=caption)
        ref = SourceRef(policy.chat_id, message_id, source_topic(source, message), account=ref_account)
        if source.topic_id and source.topic_id!='all' and str(ref.topic_id)!=source.topic_id:
            rejected[message_id]='消息不属于已绑定的话题。'
            continue
        if listen_topic and ref.topic_id != listen_topic:
            rejected[message_id] = '消息不属于本次监听话题。'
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
        elif receipt.status in ('pending', 'unknown'):
            results[message_id]['segmentSettled'] = True

    seen = {item.ref.message_id for item in available}
    priors = previous_many(SourceRef(policy.chat_id, message_id, account=ref_account) for message_id in active_ids)
    for index, message_id in enumerate(active_ids):
        if index and index % 25 == 0:
            await asyncio.sleep(0)
        if message_id in seen:
            continue
        receipt = priors.get(message_id)
        if receipt and (receipt.status == 'unknown' or (receipt.status == 'pending' and receipt.attempt_started)):
            receipt = await service.reconcile(receipt.key, policy=policy)
        # 保留已送达和在途回执，避免把新的保护标志当作未送达证据。
        if receipt and receipt.status in ('sent', 'unknown', 'content_protected', 'permission_denied') and not receipt.unstarted_forward:
            record_receipt(message_id, receipt)
        elif receipt and receipt.status == 'absent':
            results[message_id] = {'messageId': message_id, 'status': 'skipped',
                                   'receipt': str(receipt.id),
                                   'error': '来源消息已不可用，未发送。'}
        elif message_id in rejected:
            results[message_id] = {'messageId': message_id, 'status': 'content_protected', 'error': rejected[message_id]}
        elif receipt and (receipt.attempt_started or receipt.status != 'pending'):
            record_receipt(message_id, receipt)
        elif results.get(message_id, {}).get('status') == 'content_protected':
            continue
        else:
            results[message_id] = {'messageId': message_id, 'status': 'missing_media'}

    checkpoint_pending = [0]
    checkpoint_clock = [time.monotonic()]
    checkpoint_every = max(100, len(ids) // 10)

    def record(item):
        record_receipt(item.asset.ref.message_id, item.receipt)
        checkpoint_pending[0] += 1
        now = time.monotonic()
        # At most ten progress checkpoints for a fast batch; slow batches are
        # additionally bounded by elapsed time.
        if checkpoint_pending[0] >= checkpoint_every or now - checkpoint_clock[0] >= 60:
            if checkpoint is not None:
                checkpoint([results[value] for value in ids if value in results])
            checkpoint_pending[0] = 0
            checkpoint_clock[0] = now

    if rejected and checkpoint is not None:
        checkpoint([results[value] for value in ids if value in results])
    def persist():
        if checkpoint is not None and results:
            checkpoint([results[value] for value in ids if value in results])
    try:
        # Never forward the remaining members of a selection with an unavailable
        # member. Its trusted album identity cannot be established safely.
        if len(available) != len(active_ids):
            blocked_priors = previous_many(
                SourceRef(policy.chat_id, message_id, account=ref_account) for message_id in active_ids)
            settle_ids = []
            for index, message_id in enumerate(active_ids):
                if index and index % 25 == 0:
                    await asyncio.sleep(0)
                receipt = blocked_priors.get(message_id)
                if (message_id in seen and receipt and (
                        receipt.status == 'unknown'
                        or (receipt.status == 'pending' and receipt.attempt_started))):
                    receipt = await service.reconcile(receipt.key, policy=policy)
                    blocked_priors[message_id] = receipt
                if (receipt and receipt.status == 'pending' and not receipt.attempt_started
                        and receipt.ticket is None and receipt.relay is None):
                    settle_ids.append(message_id)
            if settle_ids:
                from .telegram.listen import listen_chat_id
                from .telegram.jobs import busy_message_info
                conn = getattr(store, 'conn', None)
                if conn is not None:
                    listen_chat = listen_chat_id(source.kind, source.forum, source.peer)
                    job_account = source.account if policy.ordinary_group else None
                    with conn.transaction():
                        busy_now, _ = busy_message_info(
                            conn, listen_chat, ids=settle_ids, account=job_account,
                            exclude_job=task.get('id'))
                        for message_id in settle_ids:
                            if message_id in busy_now:
                                continue
                            receipt = blocked_priors[message_id]
                            try:
                                updated = store.settle_unstarted(
                                    receipt.id, 'absent', error='本次选择含不可用成员，未拆开发送。')
                            except Exception:
                                updated = None
                            if updated is not None:
                                blocked_priors[message_id] = updated
                else:
                    for message_id in settle_ids:
                        receipt = blocked_priors[message_id]
                        try:
                            updated = store.settle_unstarted(
                                receipt.id, 'absent', error='本次选择含不可用成员，未拆开发送。')
                        except Exception:
                            updated = None
                        if updated is not None:
                            blocked_priors[message_id] = updated
            for index, message in enumerate(available):
                if index and index % 25 == 0:
                    await asyncio.sleep(0)
                receipt = blocked_priors.get(message.ref.message_id)
                # A missing sibling must not erase the persisted per-member receipt on retry.
                if receipt and (receipt.status in ('sent', 'unknown') or receipt.attempt_started):
                    record_receipt(message.ref.message_id, receipt)
                else:
                    results[message.ref.message_id] = {'messageId': message.ref.message_id, 'status': 'missing_media',
                                                     'error': '本次选择含不可用成员，未拆开发送，请重新读取并选择。'}
            for message_id in ids:
                if message_id not in results:
                    results[message_id] = {'messageId': message_id, 'status': 'skipped',
                                           'error': '本次选择含不可用成员，未拆开发送，请重新读取并选择。'}
            remaining_after_window = False
        else:
            started_collect = time.monotonic()
            await service.collect(
                policy, available, on_result=record, copies=copies,
                should_yield=lambda: time.monotonic() - started_collect >= 15.0,
            )
    except BaseException:
        try:
            persist()
        except Exception:
            pass
        raise
    persist()
    if remaining_after_window:
        raise BatchYield()
    return [results[message_id] for message_id in ids]


def auto_termination_results(conn, task, reason):
    """Settle never-started automatic receipts while preserving started sends.

    The task is ending because the source/listen binding is no longer active.
    Pending receipts created before the final delivery fence must not remain
    open forever; receipts that actually crossed start_delivery stay pending
    so the normal reconciliation path can still look them up.
    """
    from .telegram.listen import LISTEN_ORDINARY_OFFSET, worker_chat_id
    snapshot = task.get('source') or {}
    job_chat = worker_chat_id(snapshot, snapshot.get('peer'))
    account = (snapshot.get('account') or '') if job_chat >= LISTEN_ORDINARY_OFFSET else ''
    raw_chat = raw_chat_id(snapshot.get('peer'))
    ids = sorted({int(value) for value in (task.get('ids') or [])})
    if not ids:
        return []
    paused = {int(value) for value in (task.get('paused') or [])}
    active_ids = [value for value in ids if value not in paused]
    exclude_job = task.get('id')
    store = PgIntakeStore(conn)
    def settle_rows():
        from .telegram.jobs import lock_collection_submit
        from .telegram.listen import blocked_message_ids
        if hasattr(conn, 'transaction'):
            lock_collection_submit(conn, raw_chat)
        if active_ids:
            pending = conn.execute(
                "SELECT r.id, r.lane, a.source_message_id FROM intake_receipts r "
                'JOIN intake_assets a ON a.id = r.asset_id '
                "WHERE NOT a.retired AND a.source_chat_id = %s AND a.source_account = %s "
                'AND a.source_message_id = ANY(%s) AND r.lane IN (\'forward\', \'resend\') '
                "AND r.status = 'pending' AND NOT r.attempt_started "
                'AND r.ticket IS NULL AND r.relay_chat_id IS NULL AND r.relay_message_id IS NULL',
                (raw_chat, account, active_ids)).fetchall()
            blocked = blocked_message_ids(
                conn, job_chat, raw_chat, active_ids, account=account, exclude_job=exclude_job)
            for row in pending:
                if int(row['source_message_id']) in blocked:
                    continue
                store.settle(row['id'], 'absent', error=reason[:500])
            receipts = conn.execute(
                'SELECT DISTINCT ON (a.source_message_id) '
                '  a.source_message_id, r.id::text AS receipt, r.status, r.attempt_started '
                'FROM intake_receipts r JOIN intake_assets a ON a.id = r.asset_id '
                "WHERE NOT a.retired AND a.source_chat_id = %s AND a.source_account = %s "
                'AND a.source_message_id = ANY(%s) AND r.lane IN (\'forward\', \'resend\') '
                'ORDER BY a.source_message_id, '
                "  CASE r.status WHEN 'sent' THEN 0 WHEN 'pending' THEN 1 "
                "  WHEN 'unknown' THEN 2 WHEN 'absent' THEN 3 ELSE 4 END, "
                '  CASE WHEN r.attempt_started THEN 0 ELSE 1 END, r.updated_at DESC',
                (raw_chat, account, active_ids)).fetchall()
        else:
            receipts = []
        return receipts
    try:
        if hasattr(conn, 'transaction'):
            with conn.transaction():
                receipts = settle_rows()
        else:
            receipts = settle_rows()
    except Exception as exc:  # noqa: BLE001 - cleanup must not hide the denial
        print(f'自动监听任务清理失败：{type(exc).__name__}', flush=True)
        return None
    previous = {int(item.get('messageId') or 0): item for item in (task.get('results') or [])
                if isinstance(item, dict)}
    rows = {int(row['source_message_id']): row for row in receipts}
    ordered = [int(value) for value in task['ids']] if task.get('ids') else ids
    results = []
    for message_id in ordered:
        if message_id in paused and message_id in previous:
            results.append(previous[message_id])
            continue
        row = rows.get(message_id)
        if row and row['status'] == 'sent':
            results.append({'messageId': message_id, 'status': 'sent',
                            'receipt': row['receipt'], 'error': None})
        elif row and row['status'] in ('pending', 'unknown') and row['attempt_started']:
            results.append({'messageId': message_id, 'status': 'pending',
                            'receipt': row['receipt'], 'error': None})
        elif message_id in previous and previous[message_id].get('status') == 'sent':
            results.append(previous[message_id])
        else:
            results.append({'messageId': message_id, 'status': 'skipped',
                            'receipt': row['receipt'] if row else None,
                            'error': reason[:500]})
    return results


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


def _binding_valid(conn, snapshot, fixed_ids=None):
    if fixed_ids and snapshot.get('id') in fixed_ids:
        return True
    binding = conn.execute(
        'SELECT account,peer,kind,forum FROM console_sources WHERE id=%s',
        (snapshot.get('id'),)).fetchone()
    return binding is None or (
        binding['account'] == snapshot.get('account')
        and binding['peer'] == snapshot.get('peer')
        and binding['kind'] == snapshot.get('kind')
        and bool(binding['forum']) == bool(snapshot.get('forum')))


class SharedUserSession:
    """Reuse one authorized Telegram connection across a burst of claimed tasks."""
    def __init__(self, connection, account):
        self.session = ReusableUserSession(connection, account)
        self.blocked = False

    async def __aenter__(self):
        try:
            return await self.session.__aenter__()
        except BaseException:
            self.blocked = True
            raise

    async def __aexit__(self, exc_type, exc, tb):
        try:
            return await self.session.__aexit__(exc_type, exc, tb)
        except BaseException:
            self.blocked = True
            raise
        finally:
            if self.session.blocked:
                self.blocked = True

    async def close(self):
        await self.session.close()

    @property
    def session_pid(self):
        return self.session.backend_pid if self.session.lock_held else None


async def work_one(connection, relay, task, *, stop=None, fixed_ids=None, session=None):
    lease = {'id': task['id'], 'lease': task['lease']}
    if task.get('bindingError'):
        reason = task['bindingError']
        from .telegram.listen import LISTEN_ORDINARY_OFFSET, worker_chat_id
        snapshot = task.get('source') or {}
        job_chat = worker_chat_id(snapshot, snapshot.get('peer'))
        with connection() as conn:
            results = auto_termination_results(conn, task, reason)
        outcome = {'error': reason}
        defer_auto = job_chat < LISTEN_ORDINARY_OFFSET
        terminal = False
        if results is not None:
            if any(item.get('status') in ('pending', 'unknown') for item in results):
                # The binding changed while a send was already in flight. Keep
                # the receipt for manual reconciliation and stop auto-claiming
                # this task instead of looping on bindingError forever.
                terminal = True
                results = [{**item, 'status': 'skipped',
                            'error': '来源绑定已变化，已开始投递的回执待人工核对。'}
                           if item.get('status') in ('pending', 'unknown') else item
                           for item in results]
            outcome['results'] = results
            if all(item.get('status') == 'sent' for item in results):
                outcome.pop('error', None)
                defer_auto = False
        if defer_auto and not terminal:
            outcome['deferAuto'] = True
        await call('finish', {**lease, **outcome})
        return

    async def process():
        account = task['source']['account']
        await call('renew', lease)
        if task['source'].get('auto_listen'):
            with connection() as conn:
                from .telegram.listen import LISTEN_ORDINARY_OFFSET, auto_listen_current, worker_chat_id
                snapshot = task['source']
                job_chat = worker_chat_id(snapshot, snapshot.get('peer'))
                if not _binding_valid(conn, snapshot, fixed_ids):
                    error = SourceDenied('来源绑定已变化，自动采集未发送。')
                    error.defer_auto = job_chat < LISTEN_ORDINARY_OFFSET
                    raise error
                if not auto_listen_current(conn, task['source'], task['source'].get('peer')):
                    results = auto_termination_results(conn, task, '自动监听已关闭，未发送。')
                    if results is not None:
                        if any(item.get('status') in ('pending', 'unknown') for item in results):
                            task['results'] = results
                            task['paused'] = task.get('paused') or [0]
                        elif any(item.get('status') != 'sent' for item in results):
                            error = SourceDenied('自动监听已关闭，未发送。')
                            error.auto_results = results
                            raise error
                        else:
                            return results
        session_scope = session if session is not None else authorized_user(connection, account)
        async with session_scope as tg:
            # 已完成检查后再打开连接，允许登记并发起外部投递。
            with connection() as conn:
                jobs = PgTelegramJobs(conn)
                # Session lock spans Telegram I/O and receipt settlement so
                # cleanup cannot race a dispatch whose job lease later expires.
                conn.execute('SELECT pg_advisory_lock_shared(hashtextextended(%s,0))',
                             (delivery_key(raw_chat_id(task['source']['peer'])),))
                last_claim = [0.0]

                def require_lease():
                    if not jobs.renew(lease['id'], lease['lease']):
                        raise RuntimeError('收片领取令牌失效或已过期。')
                    now = time.monotonic()
                    if now - last_claim[0] >= 20:
                        renew_claimable(conn, [account])
                        last_claim[0] = now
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

                def before_delivery():
                    require_lease()
                    if task['source'].get('auto_listen'):
                        from .telegram.listen import (
                            LISTEN_ORDINARY_OFFSET, auto_listen_current, lock_listen_config_shared,
                            worker_chat_id,
                        )
                        snapshot = task['source']
                        job_chat = worker_chat_id(snapshot, snapshot.get('peer'))
                        # Serialize the listen-switch read with set_group_enabled /
                        # set_topic_mode. Keeping this xact lock through the
                        # start_delivery update orders disable vs. attempt_started.
                        lock_listen_config_shared(conn, job_chat)
                        if not _binding_valid(conn, snapshot, fixed_ids):
                            error = SourceDenied('来源绑定已变化，自动采集未发送。')
                            error.defer_auto = job_chat < LISTEN_ORDINARY_OFFSET
                            raise error
                        if not auto_listen_current(conn, snapshot, snapshot.get('peer')):
                            raise SourceDenied('自动监听已关闭，未发送。')

                def prepare_auto_task():
                    if not task['source'].get('auto_listen'):
                        return
                    from .telegram.listen import (
                        LISTEN_ORDINARY_OFFSET, auto_listen_current, worker_chat_id,
                    )
                    snapshot = task['source']
                    job_chat = worker_chat_id(snapshot, snapshot.get('peer'))
                    if not _binding_valid(conn, snapshot, fixed_ids):
                        error = SourceDenied('来源绑定已变化，自动采集未发送。')
                        error.defer_auto = job_chat < LISTEN_ORDINARY_OFFSET
                        raise error
                    if auto_listen_current(conn, snapshot, snapshot.get('peer')):
                        return
                    results = auto_termination_results(conn, task, '自动监听已关闭，未发送。')
                    if results is not None:
                        if any(item.get('status') in ('sent', 'pending', 'unknown') for item in results):
                            task['results'] = results
                            task['paused'] = task.get('paused') or [0]
                            return
                        error = SourceDenied('自动监听已关闭，未发送。')
                        error.auto_results = results
                        raise error
                    ordinary = job_chat >= LISTEN_ORDINARY_OFFSET
                    asset_account = (snapshot.get('account') or '') if ordinary else ''
                    receipts = conn.execute(
                        'SELECT DISTINCT ON (a.source_message_id) '
                        '  a.source_message_id, r.id::text AS receipt, r.status, r.attempt_started '
                        'FROM intake_receipts r JOIN intake_assets a ON a.id=r.asset_id '
                        'WHERE a.source_chat_id=%s AND a.source_account=%s '
                        "  AND a.source_message_id=ANY(%s) AND r.lane IN ('forward','resend') "
                        'ORDER BY a.source_message_id, '
                        "  CASE r.status WHEN 'sent' THEN 0 WHEN 'pending' THEN 1 WHEN 'unknown' THEN 2 ELSE 3 END, "
                        '  r.updated_at DESC',
                        (raw_chat_id(snapshot.get('peer')), asset_account, list(task['ids']))).fetchall()
                    previous = {int(item.get('messageId') or 0): item
                                for item in (task.get('results') or [])
                                if isinstance(item, dict)}
                    paused = {int(x) for x in (task.get('paused') or [])}
                    receipt_rows = {int(row['source_message_id']): row for row in receipts}
                    has_progress = any(
                        row['status'] == 'sent'
                        or (row['status'] in ('pending', 'unknown') and row['attempt_started'])
                        for row in receipt_rows.values()
                    ) or any(item.get('status') in ('sent', 'pending', 'unknown')
                             for item in previous.values())
                    if not has_progress:
                        raise SourceDenied('自动监听已关闭，未发送。')
                    prepared = []
                    for message_id in task['ids']:
                        if message_id in paused and message_id in previous:
                            prepared.append(previous[message_id])
                            continue
                        row = receipt_rows.get(message_id)
                        if row and row['status'] == 'sent':
                            prepared.append({'messageId': message_id, 'status': 'sent',
                                             'receipt': row['receipt'], 'error': None})
                        elif row and row['status'] in ('pending', 'unknown') and row['attempt_started']:
                            prepared.append({'messageId': message_id, 'status': 'pending',
                                             'receipt': row['receipt'], 'error': None})
                        elif message_id in previous and previous[message_id].get('status') not in ('pending', 'unknown'):
                            prepared.append(previous[message_id])
                        else:
                            prepared.append({'messageId': message_id, 'status': 'skipped',
                                             'receipt': None, 'error': '自动监听已关闭，未发送。'})
                    task['results'] = prepared
                    task['paused'] = task.get('paused') or [0]

                def checkpoint(results):
                    if not jobs.checkpoint(lease['id'], lease['lease'], results):
                        raise RuntimeError('收片领取令牌失效或已过期。')

                try:
                    prepare_auto_task()
                    require_lease()
                    return await collect_job(PgIntakeStore(conn, before_delivery=before_delivery), tg, relay, task,
                                             checkpoint=checkpoint)
                except SourceDenied as exc:
                    if task['source'].get('auto_listen') and getattr(exc, 'auto_results', None) is None:
                        results = auto_termination_results(conn, task, str(exc))
                        if results is not None:
                            exc.auto_results = results
                    raise

    async def renew():
        await call('renew', lease)
        try:
            with connection() as conn:
                renew_claimable(conn, [task['source']['account']])
        except psycopg.Error:
            pass

    try:
        outcome = {'results': await run_with_lease(process, renew, stop)}
    except SourceDenied as exc:
        outcome = {'error': str(exc)}
        if getattr(exc, 'auto_results', None) is not None:
            outcome['results'] = exc.auto_results
        if getattr(exc, 'defer_auto', False):
            outcome['deferAuto'] = True
    except AccountLoginRequired as exc:
        outcome = {'error': str(exc)}
        if (task.get('source') or {}).get('auto_listen'):
            outcome['deferAuto'] = True
    except AccountUnavailable as exc:
        outcome = {'error': str(exc)}
        if (task.get('source') or {}).get('auto_listen'):
            outcome['deferAuto'] = True
    except IntakeConflict as exc:
        outcome = {'error': str(exc)}
    except SOURCE_READ_DENIED:
        outcome = {'error': '该账号目前没有读取来源的权限。'}
    except AccountBusy as exc:
        outcome = {'error': str(exc), 'retryable': True}
    except BatchYield:
        outcome = {'error': '采集任务分段继续。', 'retryable': True, 'retryAfter': 1}
    except errors.FloodWaitError as exc:
        record_flood_wait(task['source']['account'], exc.seconds, db=connection)
        outcome = {'error': f'Telegram 限流，请等待 {exc.seconds} 秒。',
                   'retryAfter': max(RECHECK_SECONDS, exc.seconds)}
        if getattr(exc, 'post_send', False):
            outcome['retryable'] = True
        elif (task.get('source') or {}).get('auto_listen'):
            outcome['deferAuto'] = True
        else:
            outcome['retryable'] = True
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
                record_flood_wait(account, exc.seconds, db=connection)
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

    def cleanup_abandoned(conn, job):
        return auto_termination_results(conn, {
            'id': job.get('id'),
            'source': job.get('source_snapshot') or {},
            'ids': job.get('message_ids') or [],
            'results': job.get('results') or [],
            'paused': job.get('paused_ids') or [],
        }, '来源或账号绑定已变更，自动采集未发送。')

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
                            workers.create_task(run_source(stop, connection, relay, row['account'], registry))
                with connection() as conn:
                    jobs = PgTelegramJobs(conn)
                    jobs.advertise(accounts)
                    jobs.fail_unrouted(
                        configured, cleanup=cleanup_abandoned,
                        fixed_accounts={source.id: source.account or '' for source in registry.fixed},
                        registry=registry)
                    cleanup_marked = getattr(jobs, 'cleanup_marked_auto', None)
                    if cleanup_marked is not None:
                        cleanup_marked(cleanup_abandoned)
                await report_worker_ready('agent')
            except (OSError, psycopg.Error) as exc:
                print(f'Telegram Agent 路由：{type(exc).__name__}', flush=True)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), ACCOUNT_LEASE_SECONDS / 4)

    async with asyncio.TaskGroup() as workers:
        workers.create_task(advertise())
        for source_account in source_accounts:
            if source_account != account:
                workers.create_task(run_source(stop, connection, relay, source_account, registry))
        if account is not None or cache is not None:
            bot = BotOriginalClient(os.getenv('WVB_TELEGRAM_BOT_SOCKET'))
            access = OriginalAccess(connection, account, bot.open if bot.socket else None)
            workers.create_task(run_primary(stop, connection, relay, account, account is not None,
                                            registry, cache, relay_id, sorted(allowed_source_chats(registry)), access))


async def run_source(stop, connection, relay, account, registry=None):
    next_listen = 0.0
    fixed_ids = {source.id for source in registry.fixed} if registry is not None else None
    while not stop.is_set():
        try:
            if flood_wait_remaining(account, db=connection) > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), min(5.0, flood_wait_remaining(account, db=connection)))
                continue
            if registry is not None and time.monotonic() >= next_listen:
                try:
                    await poll_listen(connection, account, registry, stop=stop, relay=relay)
                except Exception as exc:  # noqa: BLE001 - keep claiming queued jobs
                    print(f'Telegram 监听轮询：{type(exc).__name__}', flush=True)
                finally:
                    next_listen = time.monotonic() + listen_interval()
            if stop.is_set():
                continue
            if flood_wait_remaining(account, db=connection) > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), min(5.0, flood_wait_remaining(account, db=connection)))
                continue
            task = await call('claim', {'account': account})
            if task:
                session = SharedUserSession(connection, account)
                deadline = time.monotonic() + 20.0
                burst = 0
                try:
                    while task:
                        await work_one(connection, relay, task, stop=stop, fixed_ids=fixed_ids,
                                       session=session)
                        burst += 1
                        if (stop.is_set() or session.blocked or burst >= 8
                                or time.monotonic() >= deadline
                                or flood_wait_remaining(account, db=connection) > 0):
                            break
                        pid = session.session_pid
                        if pid is None:
                            break
                        task = await call('claim', {'account': account, 'sessionPid': pid})
                finally:
                    await session.close()
                continue
        except (OSError, psycopg.Error) as exc:
            print(f'Telegram 采集：{type(exc).__name__}', flush=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 5)


async def run_primary(stop, connection, relay, account, collect, registry, cache, relay_id, allowed_chats, access):
    next_listen = 0.0
    fixed_ids = {source.id for source in registry.fixed} if registry is not None else None
    while not stop.is_set():
        try:
            flooded = account is not None and flood_wait_remaining(account, db=connection) > 0
            if account is not None and not flooded:
                await reconcile_relay(connection, relay, account)
                flooded = account is not None and flood_wait_remaining(account, db=connection) > 0
            elif account is not None:
                # Existing persisted relay events need no Telegram network access.
                with connection() as conn:
                    PgInbox(conn).drain_relay(relay)
            if account is not None and registry is not None and not flooded and time.monotonic() >= next_listen:
                try:
                    await poll_listen(connection, account, registry, stop=stop, relay=relay)
                except Exception as exc:  # noqa: BLE001 - keep claiming queued jobs
                    print(f'Telegram 监听轮询：{type(exc).__name__}', flush=True)
                finally:
                    next_listen = time.monotonic() + listen_interval()
            flooded = account is not None and flood_wait_remaining(account, db=connection) > 0
            task = (await call('claim', {'account': account})
                    if collect and not stop.is_set() and not flooded else None)
            if task:
                session = SharedUserSession(connection, account)
                deadline = time.monotonic() + 20.0
                burst = 0
                try:
                    while task:
                        await work_one(connection, relay, task, stop=stop, fixed_ids=fixed_ids,
                                       session=session)
                        burst += 1
                        if (stop.is_set() or session.blocked or burst >= 8
                                or time.monotonic() >= deadline
                                or flood_wait_remaining(account, db=connection) > 0):
                            break
                        pid = session.session_pid
                        if pid is None:
                            break
                        task = await call('claim', {'account': account, 'sessionPid': pid})
                finally:
                    await session.close()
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
