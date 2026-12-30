"""Administrator-only library changes. Each confirmation names one inspected version."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import stat
import time
from contextlib import ExitStack, contextmanager
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import store
from .assets_api import CacheDirLocator
from .intake.store import collection_key, delivery_key
from .media_preview.original import PreviewFailed, expected_original
from .telegram.jobs import PgOriginalJobs, hold_history, peer_markers

log = logging.getLogger(__name__)
MAX_ITEMS = 100
Action = Literal['remove', 'cache']


class Target(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: UUID
    proof: str | None = Field(None, pattern=r'^[0-9]{10}:[0-9a-f]{64}$')


class Batch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Action
    items: list[Target] = Field(min_length=1, max_length=MAX_ITEMS)

    @model_validator(mode='after')
    def unique_ids(self):
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError('素材 ID 不能重复。')
        return self


class Skip(Exception):
    pass


@contextmanager
def reader(db, asset_id):
    # Dedicated connection: no idle transaction during a Range stream. Closing releases the lock.
    with db() as conn:
        conn.execute('SELECT pg_advisory_lock_shared(hashtextextended(%s, 0))',
                     (f'wvb-library-reader:{asset_id}',))
        if conn.execute('SELECT 1 FROM intake_assets WHERE id=%s AND trashed_at IS NOT NULL', (asset_id,)).fetchone():
            raise HTTPException(409, '素材已移除。')
        yield


def _check_use(conn, asset_id, row, *, removing, drop_drafts=False):
    chat, message = row['source_chat_id'], row['source_message_id']
    if chat is not None:
        account = row.get('source_account') or ''
        if not conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                            (collection_key(chat, message),)).fetchone()['locked']:
            raise Skip('来源正在登记采集任务')
        overlap = conn.execute(
            "SELECT 1 FROM telegram_intake_jobs j WHERE j.source_peer::text = ANY(%s) "
            'AND j.message_ids @> jsonb_build_array(%s::bigint) '
            "AND (%s = '' OR j.account = %s) AND ("
            "j.state IN ('queued','claimed','needs_reconcile') OR (j.state = 'failed' AND EXISTS ("
            "SELECT 1 FROM jsonb_array_elements(j.results) item "
            "WHERE item->>'messageId' = %s::text AND item->>'receipt' IS NOT NULL AND EXISTS ("
            'SELECT 1 FROM intake_receipts r WHERE r.id::text = item->>\'receipt\' '
            "AND (r.status = 'unknown' OR (r.status = 'pending' AND r.attempt_started))"
            ")))) LIMIT 1",
            (peer_markers(chat), message, account, account, str(message))).fetchone()
        inflight = conn.execute(
            "SELECT 1 FROM intake_receipts r JOIN intake_assets a ON a.id=r.asset_id "
            "WHERE a.source_chat_id=%s AND a.source_message_id=%s AND a.source_account=%s "
            "AND r.lane IN ('forward','resend') AND (r.status='unknown' "
            "OR (r.status='pending' AND r.attempt_started)) LIMIT 1",
            (chat, message, account)).fetchone()
        if (overlap or inflight) and not conn.execute(
                'SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                (delivery_key(chat),)).fetchone()['locked']:
            raise Skip('该消息正在采集或发送')
        account = account or None
        from .telegram.listen import LISTEN_ORDINARY_OFFSET
        chat_key = (LISTEN_ORDINARY_OFFSET + chat) if account else chat
        if not hold_history(conn, chat, message, apply=removing, account=account, chat_key=chat_key):
            raise Skip('采集任务正在执行或等待重试')
    if conn.execute("SELECT 1 FROM intake_receipts WHERE asset_id=%s AND status='pending' AND lane NOT IN ('forward','resend') "
                    "UNION ALL SELECT 1 FROM asset_titles WHERE asset_id=%s AND (queued OR state='running') "
                    "UNION ALL SELECT 1 FROM telegram_intake_events e JOIN intake_receipts r "
                    "ON r.dedupe_key=concat('bot:',e.bot_id,':',e.chat_id,':',e.message_id) "
                    "WHERE e.kind='dm' AND e.state='queued' AND r.asset_id=%s LIMIT 1",
                    (asset_id, asset_id, asset_id)).fetchone():
        raise Skip('收片、回执核对或标题同步中')
    if not removing and row.get('origin') == 'merged':
        raise Skip('本地合并视频不能只清理原片缓存，如需释放空间请移除素材')
    if conn.execute(
        "SELECT 1 FROM video_merge_jobs WHERE state IN ('queued','running') "
        'AND (waiting_for = %s OR source_asset_ids @> to_jsonb(ARRAY[%s::text])) LIMIT 1',
        (asset_id, str(asset_id)),
    ).fetchone():
        raise Skip('素材正在参与视频合并')
    if conn.execute("SELECT 1 FROM telegram_original_jobs WHERE asset_id=%s AND state IN ('queued','claimed')",
                    (asset_id,)).fetchone():
        raise Skip('原片正在下载或等待下载')
    # Preparation retries and draft saves lock the same draft row. Check live
    # media use after taking these locks, including during the final confirmation.
    references = conn.execute(f"""
        SELECT d.id, d.version, d.title, ({store.PENDING_DRAFT_CONDITION}) AS pending,
               EXISTS (SELECT 1 FROM publish_preparations p WHERE p.work_id=d.id) AS prepared,
               EXISTS (SELECT 1 FROM publish_jobs j WHERE j.work_id=d.id) AS queued,
               EXISTS (SELECT 1 FROM publish_preparations p WHERE p.work_id=d.id
                       AND p.version=d.version AND p.state='failed') AS failed
        FROM drafts d WHERE EXISTS (
            SELECT 1 FROM episodes e WHERE e.draft_id=d.id
            AND (e.asset_id=%s OR lower(replace(e.asset_id,'-',''))=%s)
            UNION ALL
            SELECT 1 FROM draft_photos p WHERE p.draft_id=d.id
            AND (p.asset_id=%s OR lower(replace(p.asset_id,'-',''))=%s)
        ) ORDER BY d.id FOR UPDATE OF d NOWAIT""", (str(asset_id), asset_id.hex, str(asset_id), asset_id.hex)).fetchall()
    if store.has_unfinished_media_use(conn, asset_id):
        raise Skip('发布任务尚未完成')
    pending_drafts = []
    for draft in references:
        if draft['pending'] and drop_drafts and not (draft['prepared'] or draft['queued']):
            pending_drafts.append((draft['id'], draft['version'], draft['title']))
    return [(d['id'], d['version']) for d in references if d['failed']], pending_drafts


def _pending_drafts_for(conn, asset_id):
    return [(draft['id'], draft['version'], draft['title']) for draft in conn.execute(
        'SELECT d.id, d.version, d.title FROM drafts d WHERE ' + store.PENDING_DRAFT_CONDITION + ' '
        'AND EXISTS (SELECT 1 FROM episodes e WHERE e.draft_id=d.id '
        'AND (e.asset_id=%s OR lower(replace(e.asset_id,\'-\',\'\'))=%s) '
        'UNION ALL SELECT 1 FROM draft_photos p WHERE p.draft_id=d.id '
        'AND (p.asset_id=%s OR lower(replace(p.asset_id,\'-\',\'\'))=%s)) ORDER BY d.id',
        (str(asset_id), asset_id.hex, str(asset_id), asset_id.hex),
    ).fetchall()]


def _lock(conn, asset_id, *, removing, drop_drafts=False):
    # Never compete with a queued worker's nonblocking claim or promotion lock.
    if not removing and row.get('origin') == 'merged':
        raise Skip('本地合并视频不能只清理原片缓存，如需释放空间请移除素材')
    if conn.execute(
        "SELECT 1 FROM video_merge_jobs WHERE state IN ('queued','running') "
        'AND (waiting_for = %s OR source_asset_ids @> to_jsonb(ARRAY[%s::text])) LIMIT 1',
        (asset_id, str(asset_id)),
    ).fetchone():
        raise Skip('素材正在参与视频合并')
    if conn.execute("SELECT 1 FROM telegram_original_jobs WHERE asset_id=%s AND state IN ('queued','claimed')",
                    (asset_id,)).fetchone():
        raise Skip('原片正在下载或等待下载')
    if not store.lock_media_retention(conn, str(asset_id), wait=False):
        raise Skip('素材正在更新或清理')
    if not conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                        (f'wvb-library-reader:{asset_id}',)).fetchone()['locked']:
        raise Skip('素材正在读取')
    row = conn.execute('SELECT origin, trashed_at, cleanup_revision, source_chat_id, source_message_id, source_account, media_kind '
                       'FROM intake_assets WHERE id=%s FOR UPDATE NOWAIT', (asset_id,)).fetchone()
    if not row:
        raise Skip('素材不存在')
    if row['trashed_at'] is not None:
        raise Skip('素材已移除')
    row['failed_preparations'], row['pending_drafts'] = _check_use(
        conn, asset_id, row, removing=removing, drop_drafts=drop_drafts)
    if not conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS locked',
                        (f'wvb-telegram-original:{asset_id}',)).fetchone()['locked']:
        raise Skip('原片正在下载')
    return row


def _identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size <= 0:
        raise Skip('不是独占的普通原片文件')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _directory(root, stack):
    if os.name != 'posix' or not root.is_absolute() or '..' in root.parts or not root.name:
        raise Skip('当前原片目录不支持安全清理')
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    directory = os.open('/', flags)
    stack.callback(os.close, directory)
    for part in root.parts[1:]:
        directory = os.open(part, flags, dir_fd=directory)
        stack.callback(os.close, directory)
    return directory


@contextmanager
def _cache_file(cache, asset_id, jobs, *, optional=False):
    if not isinstance(cache, CacheDirLocator):
        if optional and cache is None:
            yield None
            return
        raise Skip('未配置本地原片缓存')
    with ExitStack() as stack:
        try:
            directory = _directory(cache.root, stack)
        except FileNotFoundError:
            if optional:
                yield None
                return
            raise Skip('未缓存原片') from None
        candidates = []
        for path in cache.candidates(asset_id):
            try:
                info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            candidates.append((path, _identity(info)))
        if not candidates:
            if optional:
                yield None
                return
            raise Skip('未缓存原片')
        if len(candidates) != 1:
            raise Skip('存在多个候选，无法确认归属')
        path, identity = candidates[0]
        job = jobs.get(asset_id)
        verified = job and job['verified']
        if not verified or verified.get('extension') != path.suffix or verified.get('size') != identity[2]:
            raise Skip('缺少匹配的原片核验记录')
        expected = expected_original(verified, jobs.frozen_identity(asset_id))
        if not expected.get('checksum'):
            raise Skip('缺少原片摘要')
        if not os.access('.', os.W_OK, dir_fd=directory):
            raise Skip('原片目录不可写')
        import fcntl
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        file = stack.enter_context(os.fdopen(fd, 'rb'))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Skip('原片正在读取') from None
        if _identity(os.fstat(fd)) != identity:
            raise Skip('原片已变更')
        yield directory, file, path.name, identity, expected['checksum']


def _remove(conn, candidate):
    directory, file, name, identity, checksum = candidate
    if hashlib.file_digest(file, 'sha256').hexdigest() != checksum or _identity(os.fstat(file.fileno())) != identity:
        raise Skip('原片与核验记录不一致，已保留')
    # A long hash must not outlive the transaction owning the advisory and row locks.
    conn.execute('SELECT 1')
    if _identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) != identity:
        raise Skip('原片路径已变化，请重新检查')
    # Move atomically to a fresh private directory before unlink. A swapped source is never deleted.
    temp = f'.cleanup-{uuid4().hex}'
    os.mkdir(temp, 0o700, dir_fd=directory)
    try:
        private = os.open(temp, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=directory)
        try:
            os.rename(name, name, src_dir_fd=directory, dst_dir_fd=private)
            try:
                moved = _identity(os.stat(name, dir_fd=private, follow_symlinks=False))
                # rename changes ctime. The original descriptor is still pinned and locked.
                if moved[:4] != identity[:4] or moved != _identity(os.fstat(file.fileno())):
                    raise Skip('清理期间文件已变更')
                os.unlink(name, dir_fd=private)
            except BaseException:
                # Never overwrite a new occupant when restoring the previous name.
                try:
                    os.link(name, name, src_dir_fd=private, dst_dir_fd=directory, follow_symlinks=False)
                    os.unlink(name, dir_fd=private)
                except FileExistsError:
                    # A replacement appeared at the original name; leave the private inode isolated.
                    pass
                raise
        finally:
            os.close(private)
    finally:
        os.rmdir(temp, dir_fd=directory)


def _one(conn, auth, cache, target, action, apply, *, expected_drafts=None, deleted_drafts=None):
    asset_id = target.id
    deleted_now = []
    with conn.transaction(), ExitStack() as stack:
        row = _lock(conn, asset_id, removing=apply and action == 'remove', drop_drafts=action == 'remove')
        candidate = None
        if row['media_kind'] == 'video':
            candidate = stack.enter_context(_cache_file(cache, asset_id, PgOriginalJobs(conn), optional=action == 'remove'))
        elif action == 'cache':
            raise Skip('不是视频素材')
        size = candidate[3][2] if candidate else 0
        now = int(time.time())
        expiry = int(target.proof.split(':')[0]) if apply else now + 600
        affected = row['failed_preparations'] if action == 'remove' else []
        pending_drafts = row['pending_drafts'] if action == 'remove' else []
        digest_drafts = pending_drafts if expected_drafts is None else expected_drafts
        pending_signature = sorted((str(draft_id), version, title) for draft_id, version, title in digest_drafts)
        digest = repr(('library-cleanup-v2', expiry, action, asset_id, row['cleanup_revision'], affected,
                       pending_signature, candidate[2:] if candidate else None)).encode()
        proof = f'{expiry}:{auth.sign_field_preview(digest)}'
        if not apply:
            result = {'status': 'ready', 'bytes': size, 'proof': proof}
            warnings = []
            if affected:
                warnings.append('移除后，关联的失败任务会退出发布队列，无法直接重试。')
            if warnings:
                result['warning'] = ''.join(warnings)
            return result
        if expiry < now or not hmac.compare_digest(proof, target.proof):
            raise Skip('预检已过期或素材已变化，请重新检查')
        if candidate:
            changed = conn.execute("UPDATE telegram_original_jobs SET state='missing', error=NULL "
                                   "WHERE asset_id=%s AND state IN ('ready','failed','missing')", (asset_id,))
            if changed.rowcount != 1:
                raise Skip('原片任务已变化')
        if action == 'remove':
            if expected_drafts is not None:
                current_drafts = {(str(draft_id), version, title)
                                  for draft_id, version, title in pending_drafts}
                expected_remaining = {(str(draft_id), version, title)
                                      for draft_id, version, title in expected_drafts
                                      if draft_id not in (deleted_drafts or set())}
                if current_drafts != expected_remaining:
                    raise Skip('关联草稿已变化，请重新检查')
            if pending_drafts:
                for draft_id, version, title in pending_drafts:
                    deleted = conn.execute('DELETE FROM drafts WHERE id = %s AND version = %s',
                                           (draft_id, version)).rowcount
                    if deleted != 1:
                        raise Skip(f'关联草稿「{title}」已变化，请重新检查')
                    deleted_now.append(draft_id)
            conn.execute('UPDATE intake_assets SET cleanup_revision=cleanup_revision+1, '
                         'trashed_at=clock_timestamp() WHERE id=%s', (asset_id,))
            conn.execute('DELETE FROM asset_thumbnails WHERE asset_id=%s', (asset_id,))
            conn.execute('DELETE FROM asset_photo_previews WHERE asset_id=%s', (asset_id,))
        if candidate:
            _remove(conn, candidate)
    if action == 'remove' and apply and deleted_drafts is not None:
        deleted_drafts.update(deleted_now)
    return {'status': 'success', 'bytes': size}


def cleanup_router(db, auth, cache):
    router = APIRouter()

    def item_result(conn, item, action, apply, expected_drafts, deleted_drafts):
        try:
            result = _one(conn, auth, cache, item, action, apply,
                          expected_drafts=expected_drafts, deleted_drafts=deleted_drafts)
        except Skip as exc:
            result = {'status': 'skipped', 'reason': str(exc)}
        except PreviewFailed:
            result = {'status': 'skipped', 'reason': '原片与冻结记录不一致'}
        except psycopg.errors.LockNotAvailable:
            result = {'status': 'skipped', 'reason': '素材正由其他任务处理'}
        except (OSError, psycopg.Error, ValueError):
            log.exception('Library %s %s failed for %s', 'apply' if apply else 'preview', action, item.id)
            result = {'status': 'failed', 'reason': '无法确认结果，请刷新并检查数据库或缓存目录'}
        return {'id': str(item.id), **result}

    @router.post('/api/assets/cleanup/{phase}')
    async def cleanup(phase: Literal['preview', 'apply'], body: Batch, request: Request):
        auth.require(request)
        apply = phase == 'apply'
        if any((item.proof is not None) != apply for item in body.items):
            raise HTTPException(422, '执行前必须先完成本次预检。')
        if not apply:
            def preview():
                items = []
                with db() as conn:
                    for item in body.items:
                        items.append(item_result(conn, item, body.action, False, None, set()))
                return {'action': body.action, 'items': items}
            return await run_in_threadpool(preview)

        def stream():
            with db() as conn:
                expected_drafts = ({item.id: _pending_drafts_for(conn, item.id) for item in body.items}
                                   if body.action == 'remove' else {})
                deleted_drafts = set()
                for item in body.items:
                    result = item_result(conn, item, body.action, True,
                                         expected_drafts.get(item.id), deleted_drafts)
                    yield json.dumps({'action': body.action, 'items': [result]},
                                     ensure_ascii=False) + '\n'
        return StreamingResponse(stream(), media_type='application/x-ndjson',
                                 headers={'Cache-Control': 'private, no-store',
                                          'X-Accel-Buffering': 'no'})

    return router
