"""Telegram 图片原图：核验中转回执与来源权限，选取最大静态尺寸，完整下载后登记为附件。"""
from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass
from uuid import UUID, uuid4

from telethon import errors, types

from ..attachments import AttachmentStore, sniff
from ..playback_trace import record
from .. import store as workbench_store
from .. import telegram_application
from ..intake import PgIntakeStore
from ..drafts import attachment_url
from .originals import ProtectedOriginal, RelayLocatorMissing, photo_target, relay_channel, relay_document
from .runtime import AccountUnavailable, SourceDenied, authorized_user, user_id

MAX_PHOTO_BYTES = 16 * 1024 * 1024
_DEMUXERS = {'image/jpeg': 'mjpeg', 'image/png': 'png_pipe', 'image/webp': 'webp_pipe'}


class PhotoRejected(ValueError):
    """原始图片不符合本轮读取条件，或无法解码。"""


class PhotoUnavailable(RuntimeError):
    """没有可用的 Telegram 账号或读取通道。"""


@dataclass(frozen=True)
class PhotoSizeChoice:
    kind: str
    size_type: str
    length: int
    width: int
    height: int

    @property
    def area(self) -> int:
        return self.width * self.height


def largest_photo_size(photo) -> PhotoSizeChoice:
    """从 Photo.sizes 选择分辨率最大的完整静态图（包含渐进式尺寸）。"""
    if not isinstance(photo, types.Photo):
        raise PhotoRejected('中转图片的类型与登记不符。')
    candidates = []
    for size in getattr(photo, 'sizes', None) or ():
        if isinstance(size, types.PhotoSizeProgressive):
            length = max(getattr(size, 'sizes', None) or [0])
            kind = 'progressive'
        elif isinstance(size, types.PhotoSize):
            length = getattr(size, 'size', 0)
            kind = 'static'
        else:
            # PhotoCachedSize / PhotoStrippedSize / PhotoPathSize 都是缩略图或占位符。
            continue
        width, height = getattr(size, 'w', 0), getattr(size, 'h', 0)
        if type(length) is not int or type(width) is not int or type(height) is not int:
            continue
        if length > 0 and width > 0 and height > 0:
            candidates.append(PhotoSizeChoice(kind, getattr(size, 'type', ''), length, width, height))
    if not candidates:
        raise PhotoRejected('来源图片没有可下载的完整静态尺寸。')
    choice = max(candidates, key=lambda item: (item.area, item.length))
    if choice.length > MAX_PHOTO_BYTES:
        raise PhotoRejected(f'Telegram 原图超过 {MAX_PHOTO_BYTES // (1024 * 1024)} MB 上限。')
    return choice


async def download_photo(tg, photo, size: PhotoSizeChoice) -> bytes:
    """按已核验的 Photo 身份下载所选尺寸的完整字节。"""
    location = types.InputPhotoFileLocation(
        id=photo.id, access_hash=photo.access_hash, file_reference=photo.file_reference,
        thumb_size=size.size_type)
    request_size = 512 * 1024
    chunks_limit = (size.length + request_size - 1) // request_size
    stream = tg.iter_download(location, dc_id=photo.dc_id, request_size=request_size,
                              limit=chunks_limit, file_size=size.length)
    chunks, total = [], 0
    try:
        async for chunk in stream:
            total += len(chunk)
            if total > size.length:
                raise PhotoRejected('Telegram 原图下载超过声明的字节数。')
            chunks.append(chunk)
    finally:
        await stream.close()
    if total != size.length:
        raise PhotoRejected('Telegram 原图下载不完整。')
    return b''.join(chunks)


def decodable_image(data: bytes, media_type: str | None = None) -> bool:
    """确认图片字节能被实际解码，而不仅是文件头匹配。"""
    detected = sniff(data)
    if detected is None or (media_type and detected != media_type):
        return False
    demuxer = _DEMUXERS.get(detected)
    if demuxer is None:
        return False
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'pipe',
             '-f', demuxer, '-i', 'pipe:0', '-frames:v', '1', '-f', 'null', '-'],
            input=data, capture_output=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def store_photo_attachment(db, attachments: AttachmentStore, asset_id: UUID, data: bytes, *,
                           source_photo_id: int | None = None, decode=decodable_image) -> dict:
    """校验并写入不可变附件，登记素材与附件的来源绑定。"""
    media_type = sniff(data)
    if media_type is None:
        raise PhotoRejected('只接受 JPG、PNG 或 WebP 图片。')
    if not decode(data, media_type):
        raise PhotoRejected('Telegram 原图无法解码或格式不受支持。')
    internal = AttachmentStore(attachments.root, max(attachments.max_bytes, MAX_PHOTO_BYTES))
    stored = internal.check(data, media_type, None)
    with db() as conn, conn.transaction():
        internal.write(stored, data)
        attachment = workbench_store.put_attachment(conn, stored)
        conn.execute(
            '''INSERT INTO photo_origins
                   (id, asset_id, attachment_id, original_sha256, original_size, source_photo_id)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (asset_id, attachment_id) DO NOTHING''',
            (uuid4(), asset_id, attachment['id'], stored.sha256, stored.size, source_photo_id))
        origin = conn.execute(
            '''SELECT original_sha256, original_size, source_photo_id FROM photo_origins
               WHERE asset_id = %s AND attachment_id = %s''',
            (asset_id, attachment['id'])).fetchone()
        if (origin is None or origin['original_sha256'] != stored.sha256
                or origin['original_size'] != stored.size
                or (source_photo_id is not None and origin['source_photo_id'] not in (None, source_photo_id))):
            raise PhotoRejected('已有图片原图登记与本次拉取不一致。')
    return {'id': str(attachment['id']), 'attachmentId': str(attachment['id']), 'assetId': str(asset_id),
            'url': attachment_url(attachment['id'], attachment['media_type']), 'sha256': attachment['sha256'],
            'size': attachment['size_bytes'], 'mediaType': attachment['media_type']}


def _sessions(db, accounts, source):
    found = []
    with db() as conn:
        for account in dict.fromkeys(account for account in accounts if account):
            if user_id(account) is None:
                continue
            row = conn.execute(
                "SELECT updated_at FROM account_sessions WHERE account_key = %s AND kind = 'user' "
                "AND session_status IS DISTINCT FROM 'invalid'", (account,)).fetchone()
            if row:
                found.append(account)
    return found


async def fetch_photo_original(db, registry, asset_id: UUID, attachments: AttachmentStore, *,
                               open_user=authorized_user, decode=decodable_image) -> dict:
    """拉取一条已登记图片的 Telegram 原图并保存为工作台附件。"""
    app = telegram_application.get()
    if not app.enabled or not app.relay:
        raise PhotoUnavailable('请先启用 Telegram 并配置中转频道，再读取图片原图。')
    try:
        relay = relay_channel(int(app.relay))
    except ValueError as exc:
        raise PhotoUnavailable(str(exc)) from None
    with db() as conn:
        store = PgIntakeStore(conn)
        target = photo_target(store, registry, relay, asset_id)
        asset = target.asset
        if asset.media.kind != 'photo':
            raise PhotoRejected('只有已登记的图片可以拉取原图。')
        # 原图从中转消息读取：优先使用中转账号，其次尝试来源绑定账号。
        accounts = [app.relay_account, target.source_account]
    sessions = _sessions(db, accounts, target.source)
    if not sessions:
        raise PhotoUnavailable('没有可用的 Telegram 账号读取该图片原图。')
    last = None
    data = photo = size = None
    for account in sessions:
        try:
            async with open_user(db, account) as tg:
                document = await relay_document(tg, relay, target)
                if not isinstance(document, types.Photo) or type(document.id) is not int or not document.id:
                    raise PhotoRejected('中转图片的类型或标识与登记不符。')
                selected = largest_photo_size(document)
                data = await download_photo(tg, document, selected)
                photo, size = document, selected
                break
        except (AccountUnavailable, SourceDenied, ProtectedOriginal, RelayLocatorMissing,
                errors.ForbiddenError) as exc:
            record('photo-denied')
            last = exc
            continue
        except errors.FloodWaitError as exc:
            record('photo-flood')
            last = PhotoUnavailable(f'Telegram 请求过于频繁，请约 {exc.seconds} 秒后重试。')
            continue
    if data is None:
        if isinstance(last, (PhotoRejected, ProtectedOriginal)):
            raise last
        if isinstance(last, (RelayLocatorMissing, SourceDenied)):
            raise last
        raise last if isinstance(last, PhotoUnavailable) else PhotoUnavailable(
            '当前账号没有读取该图片中转消息的权限。')
    return await asyncio.to_thread(
        store_photo_attachment, db, attachments, asset_id, data,
        source_photo_id=photo.id, decode=decode)
