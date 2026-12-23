"""原片下载只用确认的中转消息；只读预览另可核验采集时的来源。"""
from __future__ import annotations

import asyncio
import time
import os
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from telethon import errors, types, utils

from ..assets_api import CacheDirLocator
from ..frames import video_timeline_ms
from ..intake import Asset, forward_key, resend_key, same_chat_identity
from ..media_preview.retention import cache_files, try_cache_lock
from ..media_preview.original import OriginalContent, OriginalDamaged, OriginalEvidenceConflict, expected_original
from ..topics import Source, asset_chat_key, source_chat_key
from .protection import media_rejection
from .runtime import SourceDenied, resolve_source, source_topic, user_id
from ..playback_trace import record
from .source_copies import copy_identity

VIDEO_EXTENSIONS = {'video/mp4': '.mp4', 'video/quicktime': '.mov', 'video/webm': '.webm',
                    'video/x-matroska': '.mkv', 'video/x-m4v': '.m4v'}


class CacheRejected(ValueError):
    pass


class CacheConflict(CacheRejected):
    pass


class CacheBusy(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


class ProtectedOriginal(SourceDenied):
    pass


class RelayLocatorMissing(SourceDenied):
    pass


@dataclass(frozen=True)
class OriginalTarget:
    asset: Asset
    message_id: int
    source_account: str | None = None
    source: Source | None = None
    collected_after: datetime | None = None
    copy_document_id: int | None = None


def relay_channel(peer):
    if peer > 0:
        peer = utils.get_peer_id(types.PeerChannel(peer))
    relay_id, kind = utils.resolve_id(peer)
    if kind is not types.PeerChannel or not relay_id:
        raise ValueError('中转必须配置为 Telegram 频道。')
    return peer


def configured_account(value):
    account = f'user:{value}'
    return account if user_id(account) is not None else None


def allowed_source_chats(registry):
    return {source_chat_key(source.kind, source.forum, source.peer)
            for source in registry.all() if user_id(source.account) is not None}


def original_target(store, registry, relay, asset_id, *, verified=None):
    return _target(store, registry, relay, asset_id, verified, preview=False)


def preview_target(store, registry, relay, asset_id, *, verified=None):
    return _target(store, registry, relay, asset_id, verified, preview=True)


def photo_target(store, registry, relay, asset_id, *, verified=None):
    """已登记图片的 Telegram 原图读取目标；仍需有效的中转回执和来源权限。"""
    return _target(store, registry, relay, asset_id, verified, preview=False, photo=True)


def _copy_document_id(asset, receipt):
    if receipt.lane != 'forward' or not receipt.ticket:
        return None
    identity = copy_identity(receipt.ticket)
    if (not identity or not asset.ref or identity[1] != asset.ref.message_id
            or not same_chat_identity(identity[0], asset.ref.chat_id, asset.ref.account)):
        raise CacheConflict('独立副本票据与登记来源不符。')
    return identity[3]


def _target(store, registry, relay, asset_id, verified, *, preview, photo=False):
    relay = utils.resolve_id(relay_channel(relay))[0]
    if not isinstance(asset_id, UUID) or (asset := store.asset(asset_id)) is None or asset.trashed:
        raise LookupError('没有这条已登记素材。')
    if asset.source_conflict:
        raise SourceDenied('该消息的历史来源聊天类型存在冲突，请先在素材库核实并移除后再处理。')
    key = asset_chat_key(asset.ref.chat_id, asset.ref.account) if asset.ref else None
    source = next((source for source in registry.all() if asset.ref
                   and source_chat_key(source.kind, source.forum, source.peer) == key
                   and (source.topic_id in (None,'all') or source.topic_id==str(asset.ref.topic_id))), None)
    if asset.origin == 'source' and (source is None or user_id(source.account) is None):
        raise SourceDenied('该素材的来源没有有效的账号绑定。')
    require_distinct_relay(registry, relay)
    if verified is not None and verified.get('relay', relay_channel(relay)) != relay_channel(relay):
        raise CacheConflict('原片核验记录与当前中转频道不符。')
    if asset.media.kind not in (('video', 'photo') if preview or photo else ('video',)):
        raise CacheRejected('只有已登记的图片可以读取 Telegram 原图。' if photo else '只有已登记的视频可以进入原片缓存。')
    # 发送回执可归并同一条频道观察。核验后始终沿用已记录的消息位置。
    pinned = verified.get('message_id') if verified else None
    receipts = store.receipts(asset.id)
    for receipt in receipts:
        if (receipt.asset_id == asset.id and receipt.status == 'sent' and receipt.relay and
                receipt.relay[0] == relay and 0 < receipt.relay[1] < 2**31 and pinned in (None, receipt.relay[1]) and
                (not asset.ref or asset.ref.account
                 or receipt.relay != (asset.ref.chat_id, asset.ref.message_id))):
            return OriginalTarget(asset, receipt.relay[1], source.account if source else None,
                                  copy_document_id=_copy_document_id(asset, receipt))
    if verified:
        record('receipt')
        raise CacheConflict('当前中转回执与已核验的原片消息不符。')
    sent = [r for r in receipts if r.status == 'sent']
    if sent:
        if any(r.relay and r.relay[0] == relay for r in sent):
            record('receipt')
            raise CacheConflict('当前中转回执的消息编号无效或与来源重叠。')
        record('receipt')
        raise CacheConflict('已确认的回执属于其他中转频道，请核对频道设置。')
    if not preview or asset.origin != 'source':
        record('receipt')
        states = {receipt.status for receipt in receipts}
        if 'content_protected' in states:
            raise CacheConflict('来源视频受内容保护，无法投递到中转频道。请选择可用素材。')
        if receipts and all(r.unstarted_forward for r in receipts):
            raise CacheConflict('视频尚未发送到中转频道，请到采集任务中重试未送达项。')
        if 'unknown' in states:
            raise CacheConflict('Telegram 中转结果待确认，请先核对中转频道，避免重复投递。')
        if 'pending' in states:
            raise CacheConflict('视频正在投递到中转频道，请在采集任务中查看进度，送达后再试。')
        if 'permission_denied' in states:
            raise CacheConflict('Telegram 拒绝了这次投递，请检查来源账号和中转频道的发送权限。')
        if 'absent' in states:
            raise CacheConflict('视频未送达中转频道，请在采集任务中重试未送达项。')
        if 'unsupported_form' in states:
            raise CacheConflict('当前视频的投递方式不受支持，请在采集任务中查看原因。')
        raise CacheConflict('中转频道缺少这条视频的送达记录，请先核对中转频道。')
    try:
        return _source_preview(store, registry, asset, receipts)
    except CacheConflict:
        record('receipt')
        raise


def _source_preview(store, registry, asset, receipts):
    ref = asset.ref
    if not ref or not 0 < ref.message_id < 2**31 or not asset.media.size_bytes:
        raise CacheConflict('中转未确认，来源消息编号或视频大小缺失，无法核验。')
    keys = {'forward': forward_key(ref, asset.generation), 'resend': resend_key(ref, asset.generation)}
    attempts = [r for r in receipts if r.asset_id == asset.id and keys.get(r.lane) == r.key]
    if any(r.status == 'content_protected' for r in attempts):
        raise ProtectedOriginal('来源视频受内容保护，不能预览。')
    if not attempts or not hasattr(store, 'conn'):
        raise CacheConflict('中转未确认，缺少可核对的来源采集记录。')
    # 同一消息可能被不同账号重复选择。只认入库前已创建、逐成员回指本素材回执的任务。
    rows = store.conn.execute('''
        SELECT j.source_id, j.source_peer, j.account, j.source_snapshot, j.created_at
        FROM telegram_intake_jobs j JOIN intake_assets a ON a.id = %s
        WHERE j.created_at <= a.created_at AND j.message_ids @> jsonb_build_array(%s::bigint)
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(j.results) item
                      WHERE item->>'messageId' = %s AND item->>'receipt' = ANY(%s::text[]))
        ORDER BY j.created_at LIMIT 2''',
        (asset.id, ref.message_id, str(ref.message_id), [str(r.id) for r in attempts])).fetchall()
    if len(rows) != 1:
        raise CacheConflict('中转未确认，无法唯一核对采集任务和来源账号。')
    row = rows[0]
    source = registry.get(row['source_id'])
    snapshot = row['source_snapshot']
    if not isinstance(snapshot, dict) or not snapshot:
        raise CacheConflict('中转未确认，缺少采集时的来源、账号和话题快照。')
    scope = snapshot.get('intake_scope') or {}
    if (not source or not user_id(source.account) or (source.peer, source.account) != (row['source_peer'], row['account'])
            or source_chat_key(source.kind, source.forum, source.peer) != asset_chat_key(ref.chat_id, ref.account)
            or source.topic_id not in (None, 'all', str(ref.topic_id))
            or any(snapshot.get(k) != getattr(source, k) for k in ('id', 'peer', 'account', 'kind', 'forum', 'topic_id'))
            or scope.get('topic') not in (None, ref.topic_id)):
        raise SourceDenied('中转未确认，来源、话题或账号绑定与采集快照不符。')
    document_id = next((_copy_document_id(asset, r) for r in attempts if r.lane == 'forward'), None)
    return OriginalTarget(asset, ref.message_id, source.account, source, row['created_at'], document_id)


def _message_photo(message):
    media = getattr(message, 'media', None)
    if media is not None:
        photo = getattr(media, 'photo', None) if isinstance(media, types.MessageMediaPhoto) else None
        return photo if isinstance(photo, types.Photo) else None
    # Synthetic fixtures may not carry Telethon media wrappers.
    return None if getattr(message, 'web_preview', None) else getattr(message, 'photo', None)


async def preview_document(tg, relay, target, *, bot=False):
    source = target.source
    if source is None:
        return await relay_document(tg, relay, target, bot=bot)
    if bot or not target.collected_after or source.account != target.source_account:
        raise SourceDenied('仅采集时绑定的用户账号可预览来源消息。')
    peer = await resolve_source(tg, source)
    asset = target.asset
    if (not isinstance(peer, (types.Chat, types.Channel)) or peer.id != asset.ref.chat_id
            or getattr(peer, 'min', False) or getattr(peer, 'deactivated', False)
            or bool(getattr(peer, 'forum', False)) != source.can_have_topics
            or (source.peer < 0 and utils.get_peer_id(peer) != source.peer)):
        raise SourceDenied('来源聊天或论坛类型与登记不符。')
    msg = await tg.get_messages(peer, ids=target.message_id)
    if (not msg or msg.id != target.message_id or msg.chat_id != utils.get_peer_id(peer)
            or source_topic(source, msg) != asset.ref.topic_id):
        raise SourceDenied('来源消息已不可读，或消息所属聊天、话题已改变。')
    if media_rejection(msg, peer):
        raise ProtectedOriginal('来源视频受内容保护或定时销毁限制。')
    # 旧素材未保存源 document_id，采集任务开始后发生过编辑就不能证明仍为同一文档。
    if msg.edit_date and msg.edit_date >= target.collected_after.replace(microsecond=0):
        raise CacheConflict('来源消息在采集后发生过编辑，无法核实原始视频。')
    if asset.media.kind == 'photo':
        doc = _message_photo(msg)
        size = getattr(getattr(msg, 'file', None), 'size', None)
        if (not doc or type(doc.id) is not int or not doc.id
                or target.copy_document_id not in (None, doc.id)
                or msg.grouped_id != (asset.album.group_id if asset.album else None)
                or (asset.media.size_bytes not in (None, 0) and size != asset.media.size_bytes)):
            raise CacheConflict('来源图片的标识、大小或相册成员与登记不符。')
        return doc
    doc = msg.document
    duration = getattr(msg.file, 'duration', None)
    if (not doc or not doc.id or target.copy_document_id not in (None, doc.id)
            or not (msg.video or (doc.mime_type or '').startswith('video/'))
            or doc.size != asset.media.size_bytes or msg.grouped_id != (asset.album.group_id if asset.album else None)
            or (asset.media.duration_ms is not None and
                (duration is None or round(duration * 1000) != asset.media.duration_ms))):
        raise CacheConflict('来源视频的文档、大小、时长或相册成员与登记不符。')
    return doc


def require_distinct_relay(registry, relay):
    if any(source_chat_key(source.kind, source.forum, source.peer) == int(relay)
           for source in registry.all()):
        raise SourceDenied('中转频道与已配置来源重叠，不能作为原片读取目标。')


@asynccontextmanager
async def download_original(tg, document, **options):
    stream = tg.iter_download(document, **options)
    try:
        yield stream
    finally:
        await stream.close()


def _matching_content(path, expected):
    try:
        original = OriginalContent.from_path(path, expected)
        original.verify_checksum()
        return original
    except (FileNotFoundError, OriginalDamaged, OriginalEvidenceConflict):
        return None


def _verified_path(cache, asset_id, verified):
    for path in cache.candidates(asset_id):
        if path.suffix == verified['extension']:
            return path
    raise CacheConflict('原片缓存回执中的扩展名无效。')


async def resolve_relay(tg, relay, *, bot=False):
    source = Source(id='relay', kind='channel', name='中转频道', peer=relay_channel(relay))
    if not bot:
        return await resolve_source(tg, source)
    try:
        # Bot 可按明确的频道消息 ID 读取，不能用用户专属的对话列表补定位。
        peer = await tg.get_entity(source.peer)
    except (ValueError, errors.ChannelInvalidError) as exc:
        raise RelayLocatorMissing('Bot 缺少可解析的中转频道定位。') from exc
    if not isinstance(peer, types.Channel) or not peer.broadcast or peer.left or peer.min or utils.get_peer_id(peer) != relay:
        raise SourceDenied('Bot 未能核实自己有权读取指定的中转频道。')
    return peer


async def relay_document(tg, relay, target, *, bot=False):
    peer = await resolve_relay(tg, relay, bot=bot)
    message = await tg.get_messages(peer, ids=target.message_id)
    if not message or message.id != target.message_id or message.chat_id != relay:
        raise RelayLocatorMissing('中转消息不可读或与已确认回执不符。')
    if media_rejection(message, peer):
        raise ProtectedOriginal('中转视频受内容保护或定时销毁限制。')
    if target.asset.media.kind == 'photo':
        photo = _message_photo(message)
        forwarded = getattr(message, 'fwd_from', None) or getattr(message, 'reply_to', None)
        if (photo is None or type(photo.id) is not int or not photo.id
                or getattr(photo, 'access_hash', None) is None
                or (target.copy_document_id is not None
                    and (photo.id != target.copy_document_id or forwarded))):
            raise CacheRejected('中转图片的类型或标识与登记不符。')
        size = getattr(getattr(message, 'file', None), 'size', None)
        if target.asset.media.size_bytes not in (None, 0) and size != target.asset.media.size_bytes:
            raise CacheRejected('中转图片的类型或字节数与登记不符。')
        return photo
    document = getattr(message, 'document', None)
    if target.copy_document_id is not None and (getattr(document, 'id', None) != target.copy_document_id
                                                or message.fwd_from or message.reply_to):
        raise CacheConflict('中转视频的文档或消息头与独立副本回执不符。')
    mime = getattr(document, 'mime_type', None)
    size = getattr(document, 'size', None)
    if (document is None or not (message.video or (mime or '').startswith('video/')) or
            type(size) is not int or size <= 0 or target.asset.media.size_bytes not in (None, 0, size)):
        raise CacheRejected('中转视频的类型或字节数与登记不符。')
    return document


async def cache_original(cache: CacheDirLocator, open_media, relay, target, verified, save, *,
                         probe=video_timeline_ms, check_lease=lambda: None, frozen=None, guard=lambda _: nullcontext(),
                         progress=None):
    """调用方持有素材锁。先记录核验凭据，再原子公开文件，允许重启沿用暂存文件。"""
    asset = target.asset
    cache.root.mkdir(parents=True, exist_ok=True)
    staging = cache.root / f'.{asset.id}.part'
    if verified and (verified.get('relay', relay) != relay or verified.get('message_id', target.message_id) != target.message_id):
        raise CacheConflict('原片核验记录与当前中转消息不符。')
    try:
        expected = expected_original(verified, frozen)
        path = cache.candidate(asset.id)
        before = OriginalContent.from_path(path, None) if path is not None else None
    except OriginalEvidenceConflict as exc:
        raise CacheConflict(str(exc)) from None
    verified_path = _verified_path(cache, asset.id, verified) if verified and verified.get('extension') else None
    staged = None
    if verified_path is not None and 'checksum' in expected:
        staged = await asyncio.to_thread(_matching_content, staging, expected)
        if path == verified_path and (current := await asyncio.to_thread(_matching_content, path, expected)):
            if verified.get('duration_ms') is None:
                await _check_duration(probe, path, expected, current)
            with guard(verified):
                check_lease()
                if not current.still_current():
                    raise CacheConflict('现有原片在核验期间发生变化，请重试。')
                if staged and staged.still_current():
                    staging.unlink()
            return
        if staged is not None:
            if verified.get('duration_ms') is None:
                await _check_duration(probe, staging, expected, staged)
            with guard(verified):
                _install(cache, asset.id, staged, verified_path, before, check_lease)
            return

    if staging.exists() or staging.is_symlink():
        raise CacheConflict('发现无法核验的原片暂存文件，已保留，请核对后再恢复。')

    async with open_media() as (metadata, stream):
        quota_lock = try_cache_lock(cache.root / '.download-quota.lock')
        if quota_lock is None:
            raise CacheBusy('其他原片正在写入缓存，请稍后重试。')
        with quota_lock:
            await _download_to_cache(cache, metadata, stream, relay, target, verified, expected, save,
                                     staging, before, probe, check_lease, guard, progress)


async def _download_to_cache(cache, metadata, stream, relay, target, verified, expected, save,
                             staging, before, probe, check_lease, guard, progress):
    asset = target.asset
    checksum, written, created, saved = sha256(), 0, False, False
    try:
        size = metadata.size
        last_report = time.monotonic()
        last_bytes = 0
        if progress is not None:
            progress(0, size, 0)
        if expected.get('size', size) != size or (verified and
                verified.get('document_id', metadata.document_id) != metadata.document_id):
            raise CacheConflict('重取的中转文档与已固定原片的标识或大小不符。')
        used = await asyncio.to_thread(lambda: sum(info.st_size for _, info in cache_files(cache.root)))
        # 中转或发布回执可能已过期。缓存空间不足时保留现有内容，拒绝写入新原片。
        if used + size > cache.max_cache_bytes:
            raise CacheRejected('原片缓存配额不足。已保存的原片会继续保留，请检查或扩充缓存卷。')
        extension = VIDEO_EXTENSIONS.get(metadata.mime, '.mp4')
        with staging.open('xb') as file:
            created = True
            async for chunk in stream:
                written += len(chunk)
                if written > size:
                    raise CacheRejected('下载的数据超过中转消息标明的字节数。')
                checksum.update(chunk)
                file.write(chunk)
                now = time.monotonic()
                if progress is not None and (now - last_report >= 1 or written == size):
                    elapsed = now - last_report
                    speed = int((written - last_bytes) / elapsed) if elapsed >= 1 else 0
                    progress(written, size, speed)
                    last_report, last_bytes = now, written
            if written != size:
                raise CacheRejected('原片下载未达到中转消息标明的字节数。')
            file.flush()
            os.fsync(file.fileno())
        current = dict(size=size, checksum=checksum.hexdigest(), extension=extension,
                       relay=relay, message_id=target.message_id, document_id=metadata.document_id,
                       channel=metadata.channel)
        if expected.get('checksum', current['checksum']) != current['checksum']:
            raise CacheConflict('恢复下载的内容与固定原片的大小或校验值不符。')
        if verified and verified.get('extension'):
            current['extension'] = verified['extension']
        staged = await asyncio.to_thread(_matching_content, staging, {'size': size, 'checksum': current['checksum']})
        if staged is None:
            raise CacheConflict('原片暂存文件在核验期间发生变化。')
        current['duration_ms'] = await _check_duration(probe, staging, expected, staged, required=True)
        with guard(current):
            check_lease()
            save(current)
            saved = True
            _install(cache, asset.id, staged, _verified_path(cache, asset.id, current), before, check_lease)
    finally:
        if created and not saved:
            staging.unlink(missing_ok=True)


async def _check_duration(probe, path, expected, original, *, required=False):
    if not required and 'duration_ms' not in expected:
        return None
    try:
        duration = await asyncio.to_thread(probe, path)
    except ValueError as exc:
        raise CacheRejected('下载文件未通过视频轨和时长核验。') from exc
    if type(duration) is not int or duration <= 0 or not original.still_current():
        raise CacheRejected('原片时长无效或在核验期间发生变化。')
    if expected.get('duration_ms', duration) != duration:
        raise CacheConflict('恢复下载的原片时长与固定记录不符。')
    return duration


def _install(cache, asset_id, staged: OriginalContent, final: Path, before, check_lease):
    check_lease()
    if not staged.still_current() or (before is None and cache.existing(asset_id)):
        raise CacheConflict('待安装的原片或缓存目标已经变化，请重新核对。')
    if before is None:
        os.link(staged.path, final)
    else:
        if cache.existing(asset_id) != (before.path,) or not before.still_current():
            raise CacheConflict('现有原片在恢复期间发生变化，已保留现场。')
        marker = sha256(repr(before.identity[:4]).encode()).hexdigest()
        backup = final.parent / f'.{asset_id}.{marker}.damaged'
        try:
            os.link(before.path, backup, follow_symlinks=False)
        except FileExistsError:
            if backup.is_symlink() or not backup.samefile(before.path):
                raise CacheConflict('原片保留路径已被占用，已保留现有缓存。') from None
        _sync_dir(final.parent)
        if before.path != final:
            # 扩展名不一致时先保留旧副本，再让唯一的正式名称出现。
            before.path.unlink()
            os.link(staged.path, final)
        else:
            os.replace(staged.path, final)
    _sync_dir(final.parent)
    staged.path.unlink(missing_ok=True)


def _sync_dir(path):
    if os.name != 'nt':
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
