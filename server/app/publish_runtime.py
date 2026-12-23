"""正式发布配置与固定媒体读取。"""
from __future__ import annotations

import re
from typing import BinaryIO
from urllib.parse import urlsplit
from uuid import UUID

from . import store
from .assets_api import CacheDirLocator
from .attachments import AttachmentStore, IntegrityError
from .config import Settings
from .drafts import Draft, Routes
from .frames import video_timeline_ms
from .intake import PgIntakeStore
from .media_preview.original import OriginalContent, PreviewFailed, merge_original_identity
from .publish_jobs import FrozenEpisode, Original, Receipt, Settings as FreezeSettings
from .site_publish.draft import SiteCapabilities, SiteDraftAdapter, SitePublishInputError, _send
from .site_publish.script import ScriptSiteActions
from .telegram.jobs import PgOriginalJobs


def site_origin(value: str | None) -> str | None:
    if not value or any(c in '\\?#' or c.isspace() or ord(c)<32 for c in value):
        return None
    try:
        parsed = urlsplit(value or '')
        if (parsed.scheme == 'https' and parsed.hostname and parsed.username is None
                and parsed.path in ('', '/') and not parsed.query and not parsed.fragment
                and not any(c.isspace() for c in parsed.netloc)):
            port = parsed.port
            host = parsed.hostname.lower()
            host = f'[{host}]' if ':' in host else host
            return f'https://{host}' + (f':{port}' if port not in (None, 443) else '')
    except ValueError:
        pass
    return None


def missing_config(settings: Settings) -> list[str]:
    fields = {
        '站点 HTTPS 地址': site_origin(settings.site_base_url), '站点脚本令牌': settings.site_script_token,
        'Bunny 库 ID': re.fullmatch('[1-9][0-9]{0,18}',settings.bunny_library),
        'Bunny 上传密钥': settings.bunny_access_key,
        '原片缓存目录': settings.media_cache_dir,
    }
    missing = [name for name, value in fields.items() if not value or isinstance(value, str) and not value.strip()]
    if fields['站点 HTTPS 地址'] and fields['站点脚本令牌']:
        try:
            site_adapters(settings)
        except SitePublishInputError:
            missing.append('有效的站点 HTTPS 地址和脚本令牌格式')
    return missing


def missing_album_config(settings: Settings) -> list[str]:
    """发相册只需要站点连接、公开 R2 图片设置和 Telegram 图片读取。"""
    fields = {
        '站点 HTTPS 地址': site_origin(settings.site_base_url),
        '站点脚本令牌': settings.site_script_token,
        'R2 图片账户': re.fullmatch('[a-f0-9]{32}', settings.r2_account or '') is not None,
        'R2 图片桶': bool(settings.r2_image_bucket) and 3 <= len(settings.r2_image_bucket) <= 63
                      and re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', settings.r2_image_bucket or '') is not None
                      and settings.r2_image_bucket != settings.r2_download_bucket,
        'R2 图片展示域名': bool(settings.r2_image_domain),
    }
    missing = [name for name, value in fields.items() if not value or isinstance(value, str) and not value.strip()]
    if fields['站点 HTTPS 地址'] and fields['站点脚本令牌']:
        try:
            site_adapters(settings)
        except SitePublishInputError:
            missing.append('有效的站点 HTTPS 地址和脚本令牌格式')
    if fields['R2 图片展示域名']:
        try:
            from .publish_jobs.snapshot import image_domain
            image_domain(settings.r2_image_domain)
        except ValueError:
            missing.append('有效的 R2 图片展示域名')
    return missing


def site_adapters(settings: Settings, *, capabilities=SiteCapabilities(), transport=_send):
    origin = site_origin(settings.site_base_url)
    if origin is None or not settings.site_script_token:
        raise SitePublishInputError('缺少站点 HTTPS 地址或脚本令牌。')
    site = ScriptSiteActions(origin, settings.site_script_token, transport=transport, capabilities=capabilities)
    return site, SiteDraftAdapter(origin, settings.site_script_token, transport=transport, capabilities=capabilities)


def freeze_settings(settings: Settings, defaults: Routes, revision: int) -> FreezeSettings:
    return FreezeSettings(bunny_library=settings.bunny_library, image_defaults_revision=revision,
                          **defaults.model_dump(exclude_none=True))


class OriginalUnavailable(FileNotFoundError):
    pass


class OriginalPending(ValueError):
    """可在准备任务中补齐的原片缓存，正式入队时仍须通过核验。"""


def originals_for(conn, draft: Draft, *, sources=None) -> dict[str, Original]:
    intake = PgIntakeStore(conn)
    jobs = PgOriginalJobs(conn)
    originals = {}
    # Preflight and confirmation run inside the publication transaction. A concurrent
    # edit can remove the episode after the draft was loaded, before its checksum is read.
    for asset_id in sorted({episode.asset for episode in draft.episodes}):
        conn.execute('SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))',
                     (f'wvb-library-reader:{asset_id}',))
    for asset_id in dict.fromkeys(episode.asset for episode in draft.episodes):
        try:
            asset = intake.asset(UUID(asset_id))
        except ValueError:
            asset = None
        if asset is None or asset.trashed or str(asset.id) != asset_id:
            raise ValueError('草稿引用的素材未在服务端登记，请重新选择素材。')
        if sources is not None and (reason := sources.unreadable(asset)):
            raise ValueError(reason)
        job = jobs.get(asset.id)
        ready = bool(job and job['state'] == 'ready')
        numbers = '、'.join(str(i) for i, episode in enumerate(draft.episodes, 1) if episode.asset == asset_id)
        try:
            identity = merge_original_identity(job['verified'] or {}, jobs.frozen_identity(asset.id) or {}) if ready else {}
        except PreviewFailed as exc:
            raise ValueError(f'第 {numbers} 集：{exc}') from None
        if not identity.get('checksum') or not identity.get('size'):
            state = {'failed': '原片缓存恢复失败', 'queued': '原片等待缓存', 'claimed': '原片正在缓存'}.get(
                job['state'] if job else None, '原片缓存尚未核验或已失效')
            raise OriginalPending(f'第 {numbers} 集{state}，提交后将获取并核验原片。')
        originals[asset_id] = Original(ref=asset_id, version=f'intake:{asset_id}',
                                      size=identity['size'], checksum=identity['checksum'])
    return originals


def require_cached_originals(draft: Draft, originals: dict[str, Original], media_cache_dir) -> None:
    if draft.mode == 'album' or not draft.episodes:
        return
    if media_cache_dir is None:
        raise ValueError('原片缓存目录尚未配置。')
    cache = CacheDirLocator(media_cache_dir)
    problems = []
    for number, episode in enumerate(draft.episodes, 1):
        original = originals[episode.asset]
        try:
            if cache.verified_content(UUID(episode.asset), None, original.model_dump()) is None:
                problems.append(f'第 {number} 集的已核验原片缓存当前不可读。')
        except PreviewFailed as exc:
            problems.append(f'第 {number} 集：{exc}')
        except OSError:
            problems.append(f'第 {number} 集的已核验原片缓存当前不可读。')
    if problems:
        raise OriginalPending(' '.join((*problems, '提交后将重新获取并核验原片。')))


def source_receipt_identity(episode: FrozenEpisode, receipt: Receipt | None) -> dict:
    source = receipt.data if receipt is not None else {}
    if (source.get('source_version') != episode.original.version or source.get('size') is None
            or source.get('checksum') is None):
        raise OriginalUnavailable('分集缺少与冻结版本相符的成功原片回执，请核对原片恢复记录。')
    try:
        return merge_original_identity(episode.original.model_dump(), {'checksum': episode.media_revision}, source)
    except PreviewFailed as exc:
        raise OriginalUnavailable(str(exc)) from None


class PublishFiles:
    def __init__(self, conn, settings: Settings):
        self.conn = conn
        self.cache = CacheDirLocator(settings.media_cache_dir) if settings.media_cache_dir is not None else None
        self.attachments = AttachmentStore(settings.attachment_dir, settings.max_attachment_bytes)

    def _asset_id(self, episode: FrozenEpisode) -> UUID:
        if episode.original.ref != episode.asset_id or episode.original.version != f'intake:{episode.asset_id}':
            raise OriginalUnavailable('原片定位与冻结素材版本不符，请核对记录后恢复。')
        try:
            return UUID(episode.asset_id)
        except ValueError:
            raise OriginalUnavailable('冻结原片的素材标识无效，请核对记录后恢复。') from None

    def _original_content(self, asset_id: UUID, identity: dict) -> OriginalContent:
        if self.cache is None:
            raise OriginalUnavailable('原片缓存目录尚未配置。')
        path = self.cache.candidate(asset_id)
        if path is None:
            raise OriginalUnavailable('原片缓存不可读。请通过素材的原片缓存接口查询或恢复。')
        return OriginalContent.from_path(path, identity)

    def original(self, episode: FrozenEpisode, *, source_receipt: Receipt | None) -> BinaryIO:
        identity = source_receipt_identity(episode, source_receipt)
        try:
            original = self._original_content(self._asset_id(episode), identity)
            file = original.path.open('rb')
            try:
                original.hash_reader(file)
            except BaseException:
                file.close()
                raise
            return file
        except PreviewFailed as exc:
            raise OriginalUnavailable(str(exc)) from None
        except OriginalUnavailable:
            raise
        except OSError:
            raise OriginalUnavailable('冻结原片缓存不可读，请恢复同一原片后重试。') from None

    def source(self, episode: FrozenEpisode) -> Receipt:
        asset_id = self._asset_id(episode)
        try:
            identity = merge_original_identity(episode.original.model_dump(), {'checksum': episode.media_revision})
            if 'size' not in identity or 'checksum' not in identity:
                jobs = PgOriginalJobs(self.conn)
                identity = merge_original_identity(identity, jobs.frozen_identity(asset_id) or {},
                                                   jobs.verification(asset_id) or {})
            if 'size' not in identity or 'checksum' not in identity:
                raise OriginalUnavailable('旧版冻结原片缺少可信的大小或摘要，请核对原片恢复记录。')
            original = self._original_content(asset_id, identity)
            checksum = original.verify_checksum()
            duration_ms = video_timeline_ms(original.path)
            if not original.still_current():
                raise OriginalUnavailable('原片核验时缓存内容发生变化。请确认缓存恢复后重试。')
        except OriginalUnavailable:
            raise
        except PreviewFailed as exc:
            raise OriginalUnavailable(str(exc)) from None
        except OSError:
            raise OriginalUnavailable('冻结原片缓存不可读，请恢复同一原片后重试。') from None
        except ValueError:
            raise OriginalUnavailable('无法核验冻结原片的时长或视频轨。请恢复原片缓存。') from None
        if duration_ms <= 0 or identity.get('duration_ms', duration_ms) != duration_ms:
            raise OriginalUnavailable('原片大小或时长与冻结登记不符。请恢复原片缓存。')
        return Receipt(data={'source_version': episode.original.version, 'duration_ms': duration_ms,
                             'size': original.size, 'checksum': checksum})

    def attachment(self, attachment_id: UUID) -> BinaryIO:
        row = store.get_attachment(self.conn, attachment_id)
        if row is None:
            raise FileNotFoundError('冻结图片附件尚不可读。')
        try:
            return self.attachments.verify(row['storage_key'], row['sha256']).open('rb')
        except IntegrityError:
            raise FileNotFoundError('冻结图片附件完整性核验失败。') from None
