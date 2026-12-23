"""Bind one explicit selection to one new-copy job. No Telegram I/O here."""
import hashlib
import json
import secrets
import time
from dataclasses import asdict
from uuid import UUID

from fastapi import HTTPException
from psycopg.errors import LockNotAvailable

from ..intake import raw_chat_id
from ..intake.store import collection_key
from ..topics import is_ordinary_group
from .jobs import hold_history_many, lock_collection_submit, peer_markers


def source_revision(conn, source):
    row = conn.execute('SELECT revision,peer,account,topic_id,forum,kind FROM console_sources WHERE id=%s',
                       (source.id,)).fetchone()
    if row and any(row[k] != getattr(source, k) for k in ('peer', 'account', 'topic_id', 'forum', 'kind')):
        raise HTTPException(409, '来源绑定已改变，请重新读取历史。')
    return row['revision'] if row else None


def selection(conn, source, ids, *, lock=False):
    chat = raw_chat_id(source.peer)
    account = (source.account or '') if is_ordinary_group(source) else ''
    if lock:
        from .listen import listen_chat_id
        conn.execute('SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))',
                     (f'wvb-listen-config:{listen_chat_id(source.kind, source.forum, source.peer)}',))
        if not conn.execute('SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,0)) AS locked',
                            (collection_key(chat),)).fetchone()['locked']:
            raise HTTPException(409, '该来源正在清理，本次未提交，请稍后重试。')
        lock_collection_submit(conn, chat)
    rows = conn.execute('''SELECT a.id,a.source_message_id,a.generation,a.cleanup_revision,a.trashed_at,a.source_account,
        a.source_conflict,
        EXISTS (SELECT 1 FROM intake_assets h JOIN intake_receipts r ON r.asset_id=h.id
                WHERE h.source_chat_id=a.source_chat_id AND h.source_account=a.source_account
                AND h.source_message_id=a.source_message_id
                AND r.status IN ('pending','unknown')) AS uncertain
        FROM intake_assets a WHERE NOT a.retired
        AND (a.source_chat_id=%s OR (a.source_conflict AND %s = ANY(a.source_conflict_chats)))
        AND (a.source_account=%s OR (%s <> '' AND a.source_account='user:0') OR a.source_conflict)
        AND a.source_message_id=ANY(%s)
        ORDER BY a.source_message_id, CASE WHEN a.source_account=%s THEN 1 ELSE 0 END'''
        + (' FOR UPDATE OF a' if lock else ''), (chat, chat, account, account, ids, account))
    return {row['source_message_id']: dict(id=str(row['id']), revision=row['cleanup_revision'],
            generation=row['generation'],
            removed=row['trashed_at'] is not None,
            conflict=((bool(account) and row['source_account'] == 'user:0') or bool(row['source_conflict']))
                     and row['trashed_at'] is None,
            uncertain=row['uncertain'])
            for row in rows}


def submit(jobs, source, ids, scope, app, *, preview, proof, sign):
    conn = jobs.conn
    fingerprint = hashlib.sha256(proof.encode()).hexdigest() if proof else None
    # The caller holds the application row lock. A lost response can be recovered
    # even after completion, expiry, or another removal, without consuming a new version.
    if proof:
        used = conn.execute('SELECT id FROM telegram_intake_jobs WHERE confirmation_hash=%s', (fingerprint,)).fetchone()
        if used:
            job = jobs.get(used['id'])
            if (job['source_id'], job['account'], job['source_peer'], job['message_ids'],
                    job['source_snapshot'].get('intake_scope')) != (source.id, source.account, source.peer, ids, scope):
                raise HTTPException(409, '确认与所选来源、消息或范围不符。')
            return job
    rows = selection(conn, source, ids, lock=True)
    conflict = [i for i in ids if rows.get(i, {}).get('conflict')]
    if conflict:
        raise HTTPException(409, f'消息 {sorted(conflict)} 的历史来源账号归属不明确，请先在素材库核实并移除后再重采。')
    removed = [i for i in ids if i in rows and rows[i]['removed']]
    removed_set = set(removed)
    # A first-time member in a mixed album has no asset until the Agent reads it.
    # Reserve it with the rest of the selection, so an overlapping job cannot
    # take its pending receipt and deliver that member separately.
    chat = raw_chat_id(source.peer)
    account = source.account if is_ordinary_group(source) else None
    from .listen import listen_chat_id, worker_chat_id
    source_chat_key = listen_chat_id(source.kind, source.forum, source.peer)
    overlaps = conn.execute(
        "SELECT state,source_peer,source_snapshot,message_ids,paused_ids,"
        "CASE WHEN state='needs_reconcile' THEN results ELSE '[]'::jsonb END AS results "
        "FROM telegram_intake_jobs j WHERE state IN ('queued','claimed','needs_reconcile') "
        "AND source_peer::text=ANY(%s) AND (%s::text IS NULL OR j.account=%s) AND EXISTS ("
        "SELECT 1 FROM jsonb_array_elements_text(j.message_ids) m WHERE m::bigint=ANY(%s))",
        (peer_markers(chat), account, account, sorted({int(value) for value in ids}))).fetchall()
    busy = set()
    selected = {int(value) for value in ids}
    album_groups = {
        int(row['source_message_id']): int(row['album_group_id'])
        for row in conn.execute(
            'SELECT DISTINCT ON (source_message_id) source_message_id, album_group_id '
            'FROM intake_assets WHERE source_chat_id = %s AND source_account = %s '
            'AND NOT retired AND source_message_id = ANY(%s) AND album_group_id IS NOT NULL '
            'ORDER BY source_message_id, generation DESC',
            (chat, account or '', sorted(selected))).fetchall()
    }
    completed_statuses = {'sent'}
    for job in overlaps:
        if worker_chat_id(job.get('source_snapshot'), job['source_peer']) != source_chat_key:
            continue
        paused = {int(value) for value in (job['paused_ids'] or [])}
        unpaused = {int(value) for value in (job['message_ids'] or [])} - paused
        overlap = unpaused & selected
        if not overlap:
            continue
        if job['state'] != 'needs_reconcile':
            busy |= overlap
            continue
        results = job.get('results') or []
        unresolved = {
            int(item.get('messageId') or 0) for item in results
            if item.get('status') in ('unknown', 'pending')
            and int(item.get('messageId') or 0) not in paused
        }
        if paused and not unresolved:
            continue
        blocked_job = bool(paused) or any(item.get('status') == 'missing_media' for item in results)
        if blocked_job:
            busy |= (overlap & unresolved) - removed_set
        else:
            done = {
                int(item.get('messageId') or 0) for item in results
                if item.get('status') in completed_statuses
                and int(item.get('messageId') or 0) in overlap
                and int(item.get('messageId') or 0) not in album_groups
            }
            busy |= (overlap - done) - removed_set
    if removed_set and not busy:
        try:
            checked = hold_history_many(conn, chat, sorted(removed_set), apply=False, account=account,
                                        chat_key=source_chat_key)
        except LockNotAvailable:
            raise HTTPException(409, '所选已移除消息所在任务正在采集或等待重试，本次未提交。') from None
        busy |= {message for message, ok in checked.items() if not ok}
    if busy:
        raise HTTPException(409, f'消息 {sorted(busy)} 已在其他采集任务中，本次未提交。')
    if not removed:
        if proof:
            raise HTTPException(409, '重采范围已改变，请重新选择。')
        if preview:
            return {'removed': [], 'unknown': [], 'proof': None}
        if not jobs.claimable(source.account):
            raise HTTPException(409, '绑定账号未登录，或当前没有 Agent 可领取该账号的任务。')
        return jobs.enqueue(source, ids, scope=scope)
    if not sign:
        raise HTTPException(503, '未配置重采确认。')
    if not preview and not proof:
        raise HTTPException(409, '所选消息含已移除素材，请在采集历史重新选择并确认发送新副本。')
    revision = source_revision(conn, source)
    expiry = int(proof.split(':')[0]) if proof else int(time.time()) + 600
    binding = ['recollect-v1', expiry, asdict(source), revision, app.revision, app.relay, ids, scope, rows]
    expected = f'{expiry}:' + sign(json.dumps(binding, sort_keys=True).encode())
    if proof and (expiry < time.time() or not secrets.compare_digest(proof, expected)):
        raise HTTPException(409, '确认已过期或素材、来源、范围已改变，请重新预检。')
    if not jobs.claimable(source.account):
        raise HTTPException(409, '请先登录绑定账号并检查 Agent。')
    if preview:
        return {'removed': removed, 'unknown': [i for i in removed if rows[i]['uncertain']], 'proof': expected}
    try:
        fenced = hold_history_many(conn, raw_chat_id(source.peer), removed, apply=True, account=account,
                                   chat_key=source_chat_key)
    except LockNotAvailable:
        raise HTTPException(409, '所选已移除消息所在任务正在采集或等待重试，本次未提交。') from None
    failed = [message for message in removed if not fenced.get(message)]
    if failed:
        raise HTTPException(409, f'消息 {failed[0]} 正在采集或等待重试，本次未提交。')
    copies = {}
    updated = {str(row['id']): int(row['cleanup_revision']) for row in conn.execute(
        'UPDATE intake_assets a SET cleanup_revision = a.cleanup_revision + 1 '
        'FROM unnest(%s::uuid[]) AS ids(id) WHERE a.id = ids.id '
        'RETURNING a.id, a.cleanup_revision',
        ([UUID(rows[i]['id']) for i in removed],)).fetchall()}
    for i in removed:
        row = rows[i]
        copies[str(i)] = dict(id=row['id'], revision=updated.get(str(row['id']), row['revision'] + 1),
                              generation=row['generation'] + 1)
    plan = dict(copies=copies, sourceRevision=revision, applicationRevision=app.revision, relay=app.relay)
    return jobs.enqueue(source, ids, scope=scope, recollect=plan, confirmation_hash=fingerprint)
