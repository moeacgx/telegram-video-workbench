"""Bind one explicit selection to one new-copy job. No Telegram I/O here."""
import hashlib
import json
import secrets
import time
from dataclasses import asdict

from fastapi import HTTPException
from psycopg.errors import LockNotAvailable

from ..intake import raw_chat_id
from ..intake.store import collection_key
from .jobs import hold_history


def source_revision(conn, source):
    row = conn.execute('SELECT revision,peer,account,topic_id,forum,kind FROM console_sources WHERE id=%s',
                       (source.id,)).fetchone()
    if row and any(row[k] != getattr(source, k) for k in ('peer', 'account', 'topic_id', 'forum', 'kind')):
        raise HTTPException(409, '来源绑定已改变，请重新读取历史。')
    return row['revision'] if row else None


def selection(conn, source, ids, *, lock=False):
    chat = raw_chat_id(source.peer)
    if lock:
        keys = [collection_key(chat, i) for i in sorted(ids)]
        locks = conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(k,0)) AS locked '
                             'FROM unnest(%s::text[]) AS keys(k)', (keys,))
        for i, result in zip(sorted(ids), locks):
            if not result['locked']:
                raise HTTPException(409, f'消息 {i} 正在采集或清理，本次未提交。')
    rows = conn.execute('''SELECT a.id,a.source_message_id,a.generation,a.cleanup_revision,a.trashed_at,
        EXISTS (SELECT 1 FROM intake_assets h JOIN intake_receipts r ON r.asset_id=h.id
                WHERE h.source_chat_id=a.source_chat_id AND h.source_message_id=a.source_message_id
                AND r.status IN ('pending','unknown')) AS uncertain
        FROM intake_assets a WHERE NOT a.retired AND a.source_chat_id=%s AND a.source_message_id=ANY(%s)
        ORDER BY a.source_message_id''' + (' FOR UPDATE OF a' if lock else ''), (chat, ids))
    return {row['source_message_id']: dict(id=str(row['id']), revision=row['cleanup_revision'],
            generation=row['generation'], removed=row['trashed_at'] is not None, uncertain=row['uncertain'])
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
    removed = [i for i in ids if i in rows and rows[i]['removed']]
    # A first-time member in a mixed album has no asset until the Agent reads it.
    # Reserve it with the rest of the selection, so an overlapping job cannot
    # take its pending receipt and deliver that member separately.
    chat = raw_chat_id(source.peer)
    fresh = set(ids) - rows.keys()
    if fresh:
        overlaps = conn.execute("SELECT source_peer,message_ids,confirmation_hash FROM telegram_intake_jobs "
                                "WHERE state IN ('queued','claimed','needs_reconcile') AND paused_ids='[]'::jsonb "
                                "AND source_peer::text=ANY(%s) AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(message_ids) m "
                                "WHERE m::bigint=ANY(%s))", ([str(chat), f'-{chat}', f'-100{chat}'], sorted(fresh)))
        for job in overlaps:
            if (removed or job['confirmation_hash']) and raw_chat_id(job['source_peer']) == chat:
                busy = sorted(fresh.intersection(job['message_ids']))
                raise HTTPException(409, f'消息 {busy} 已在其他采集任务中，本次未提交。')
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
    copies = {}
    for i in removed:
        try:
            available = hold_history(conn, raw_chat_id(source.peer), i, apply=not preview)
        except LockNotAvailable:
            available = False
        if not available:
            raise HTTPException(409, f'消息 {i} 正在采集或等待重试，本次未提交。')
        if not preview:
            row = rows[i]
            conn.execute('UPDATE intake_assets SET cleanup_revision=cleanup_revision+1 WHERE id=%s', (row['id'],))
            copies[str(i)] = dict(id=row['id'], revision=row['revision'] + 1, generation=row['generation'] + 1)
    if preview:
        return {'removed': removed, 'unknown': [i for i in removed if rows[i]['uncertain']], 'proof': expected}
    plan = dict(copies=copies, sourceRevision=revision, applicationRevision=app.revision, relay=app.relay)
    return jobs.enqueue(source, ids, scope=scope, recollect=plan, confirmation_hash=fingerprint)
