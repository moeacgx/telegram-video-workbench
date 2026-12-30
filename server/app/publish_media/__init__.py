"""执行已领取的媒体步骤，返回供 JobService 写入的回执或状态。"""
from __future__ import annotations

from hashlib import file_digest, sha256
from io import BytesIO, SEEK_END
from typing import BinaryIO

from ..attachments import sniff
from ..drafts import EXT
from ..publish_jobs import Claim, FrozenSnapshot, Receipt
from ._common import Checkpoint, MediaResult, RemoteError, encode_webp
from .bunny import BunnyClient, BunnyMedia, BunnyStreamMediaClient, BunnyVideo
from .r2 import ObjectInfo, Part, R2Client, R2Media, S3R2Client

__all__ = ['BunnyClient', 'BunnyStreamMediaClient', 'BunnyVideo', 'MediaResult', 'ObjectInfo', 'Part',
           'PublishMedia', 'R2Client', 'RemoteError', 'S3R2Client']

_IMAGE_TYPES = {extension: mime for mime, extension in EXT.items()}


class PublishMedia:
    def __init__(self, bunny: BunnyClient, r2: R2Client, *, bunny_chunk_size: int = 8 * 1024**2,
                 r2_part_size: int = 16 * 1024**2, resolve_client=None):
        self.bunny = BunnyMedia(bunny, bunny_chunk_size)
        self.r2 = R2Media(r2, r2_part_size) if r2 is not None else None
        self.resolve_client = resolve_client
        self.part_size = r2_part_size

    def _storage(self, snapshot, claim, save, image=None):
        if self.resolve_client:
            return self.resolve_client(snapshot,claim,save,image,self.part_size)
        if snapshot.storage or (image and image.storage) or not self.r2:
            raise ValueError('缺少冻结账户客户端。')
        return self.r2

    def run(self, snapshot: FrozenSnapshot, claim: Claim, save: Checkpoint, *, file: BinaryIO | None = None,
            source_receipt: Receipt | None = None, upload_receipt: Receipt | None = None,
            stamp_bytes: bytes | None = None) -> MediaResult:
        """文件由调用方按原片版本或附件 ID 打开，须可定位且在调用期间保持不可变。

        save 同步保存检查点，可由调用方同时续租。回写状态时，succeeded 用 complete，
        retry 用 retryable，failed 用已核验的 Bunny 处理失败状态，
        unknown 用 abandon 或 unresolved，absent 用 confirm_absent。
        bunny_ready 的 upload_receipt 来自同一快照和分集的 bunny_upload 成功步骤。
        """
        if claim.key != snapshot.key:
            raise ValueError('媒体领取凭据与发布快照不匹配')
        kind, subject = claim.step.kind, claim.step.subject
        if kind == 'image':
            return self._image(snapshot, claim, save, file, stamp_bytes=stamp_bytes)
        if kind not in ('bunny_upload', 'bunny_ready', 'r2_original'):
            raise ValueError('发布媒体适配器不支持该步骤')
        episode = next((e for e in snapshot.episodes if str(e.episode_id) == subject), None)
        if episode is None:
            raise ValueError('发布快照中找不到该分集')
        if kind == 'bunny_ready':
            if upload_receipt is None or claim.action != 'execute':
                raise ValueError('Bunny 就绪核验需要已验证的上传回执和执行凭据')
            need_dimensions = snapshot.compose_cover and snapshot.gallery[0].episode_id == episode.episode_id
            return self.bunny.ready(snapshot, upload_receipt, save, need_dimensions=need_dimensions)

        source = source_receipt.data if source_receipt is not None else {}
        if source and source.get('source_version') != episode.original.version:
            raise ValueError('原片回执与冻结版本不匹配')
        if episode.media_revision and (source.get('checksum'), source.get('size')) != (
                episode.media_revision, episode.original.size):
            raise ValueError('原片回执大小或校验值与冻结版本不符')
        if kind == 'bunny_upload':
            return self.bunny.upload(snapshot, episode, claim, save, file, source_receipt)
        info = self._object_info(claim, file, 'application/octet-stream',
                                 size=episode.original.size or source.get('size'),
                                 checksum=episode.original.checksum or source.get('checksum'))
        if info is None:
            if claim.action == 'execute':
                return MediaResult('failed', reason='R2 原片缓存大小或校验值与冻结版本不符，请恢复原片后重试。')
            file = None
            info = self._object_info(claim, None, 'application/octet-stream', size=episode.original.size or source.get('size'),
                                     checksum=episode.original.checksum or source.get('checksum'))
            if info is None:
                return self._mismatch(claim)
        return self._storage(snapshot,claim,save).store(claim, save, snapshot.download_bucket, episode.object_key, info, file,
                             allow_completion=claim.checkpoint.get('completion_requested') is True)

    def _image(self, snapshot, claim, save, file, *, stamp_bytes: bytes | None = None):
        image = next((image for image in (snapshot.cover, *snapshot.gallery) if image.step_subject == claim.step.subject), None)
        if image is None:
            raise ValueError('发布快照中找不到该图片')
        content_type = _IMAGE_TYPES[image.extension]
        if file is not None:
            file.seek(0)
            raw = file.read()
            source_type = sniff(raw)
            if not source_type or (image.origin and image.origin.image_sha256 != sha256(raw).hexdigest()):
                return self._mismatch(claim)
            # 站点托管先校验源文件，构造表单时再编码。R2 在写对象之前编码。
            if image.webp_quality and image.mode == 'site':
                return MediaResult.success(attachment_id=str(image.attachment_id), checksum=sha256(raw).hexdigest())
            if image.webp_quality:
                try:
                    raw = encode_webp(raw, image.webp_quality, watermark=image.watermark, stamp_bytes=stamp_bytes)
                except ValueError as exc:
                    return MediaResult('retry', reason=str(exc))
            elif source_type != content_type:
                return self._mismatch(claim)
            file = BytesIO(raw)
        checksum = image.origin.image_sha256 if image.origin and not image.webp_quality else None
        info = self._object_info(claim, file, content_type, checksum=checksum)
        if info is None and claim.action == 'reconcile' and file is not None:
            file = None
            info = self._object_info(claim, None, content_type, checksum=checksum)
        if info is None:
            return self._mismatch(claim)
        attachment_id = str(image.attachment_id)
        if image.mode == 'site':
            if file is None or claim.action != 'execute':
                return MediaResult('retry', reason='站点图片附件尚不可读')
            return MediaResult.success(attachment_id=attachment_id, checksum=info.checksum)
        if not image.bucket or not image.object_key or not image.url:
            raise ValueError('R2 图片缺少有效的冻结公开路由')
        return self._storage(snapshot,claim,save,image).store(claim, save, image.bucket, image.object_key, info, file,
                             public_url=image.url, attachment_id=attachment_id)

    @staticmethod
    def _object_info(claim, file, content_type, *, size=None, checksum=None):
        saved_size, saved_checksum = claim.checkpoint.get('size'), claim.checkpoint.get('checksum')
        if ((size is not None and saved_size is not None and size != saved_size)
                or (checksum and saved_checksum and checksum != saved_checksum)):
            return None
        size, checksum = size or saved_size, checksum or saved_checksum
        if file is None:
            return ObjectInfo(size or 0, checksum, content_type)
        try:
            actual_size = file.seek(0, SEEK_END)
            file.seek(0)
            actual_checksum = file_digest(file, 'sha256').hexdigest()
            file.seek(0)
        except (OSError, ValueError):
            return None
        if (size is not None and actual_size != size) or (checksum and actual_checksum != checksum):
            return None
        return ObjectInfo(actual_size, actual_checksum, content_type)

    @staticmethod
    def _mismatch(claim):
        status = 'unknown' if claim.action == 'reconcile' else 'retry'
        return MediaResult(status, reason='本地文件大小、校验和或图片类型与冻结内容不符')
