"""API 和发布进程对可信能力状态使用同一套判定。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, ValidationError

from .config import Settings
from .publish_jobs import FrozenAlbumSnapshot, FrozenImage, FrozenSnapshot
from .publish_jobs.snapshot import Checksum, NonEmpty, image_domain, is_album, price_blocker, r2_bucket
from .publish_runtime import site_origin
from .site_publish.draft import ImageRoutes, SiteCapabilities, site_version
from .site_publish.script import DRAFT_BLOCKER, DOWNLOAD_BLOCKER, PUBLICATION_BLOCKER


class PublishTarget(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    site: str | None
    bunny_library: str
    download_bucket: str | None
    image_bucket: str | None
    image_domain: str | None

    @classmethod
    def from_settings(cls, settings: Settings) -> PublishTarget:
        try:
            domain = image_domain(settings.r2_image_domain)
        except ValueError:
            domain = None
        return cls(site=site_origin(settings.site_base_url), bunny_library=settings.bunny_library,
                   download_bucket=r2_bucket(settings.r2_download_bucket), image_bucket=r2_bucket(settings.r2_image_bucket),
                   image_domain=domain)

    @property
    def base(self):
        return self.site, self.bunny_library


class PublishCapability(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    protocol: Literal[1, 2] = 1
    revision: int = Field(default=0,ge=0)
    missing: tuple[str,...] = ()
    r2_account: str | None = None
    r2_credentials: StrictBool = False
    target: PublishTarget
    configured: StrictBool
    draft: StrictBool
    download: StrictBool
    publication: StrictBool
    album_configured: StrictBool = False
    album_missing: tuple[str, ...] = ()
    write_fence: StrictBool = False
    url_routes: frozenset[ImageRoutes]


class SiteDeploymentEvidence(BaseModel):
    """发布进程从受信任的本地文件读取的部署验收引用。"""

    model_config = ConfigDict(extra='forbid', frozen=True)

    contract: Literal['workbench-publication-248']
    target: PublishTarget
    script_token_sha256: Checksum
    original_endpoint: NonEmpty
    valid_until: AwareDatetime
    draft: NonEmpty | None = None
    download: NonEmpty | None = None
    publication: NonEmpty | None = None
    write_fence: NonEmpty | None = None
    owner_key_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,128}$')
    image_routes: tuple[tuple[ImageRoutes, NonEmpty], ...] = Field(default=(), max_length=4)

    def capabilities(self, target: PublishTarget, settings: Settings) -> SiteCapabilities:
        fingerprint = sha256((settings.site_script_token or '').encode()).hexdigest()
        if (self.target != target or self.valid_until <= datetime.now(UTC) or not settings.site_script_token
                or not compare_digest(self.script_token_sha256, fingerprint)
                or self.original_endpoint != original_endpoint(settings)):
            return SiteCapabilities()
        return SiteCapabilities(draft=bool(self.draft), download_registration=bool(self.download),
                                publication=bool(self.publication), write_fence=bool(self.write_fence and self.owner_key_id),
                                owner_key_id=self.owner_key_id,
                                confirmed_url_routes=frozenset(route for route, _ in self.image_routes))


def original_endpoint(settings: Settings) -> str:
    return f'https://{settings.r2_account}.r2.cloudflarestorage.com'


def read_deployment_capabilities(path: str | None, target: PublishTarget, settings: Settings) -> SiteCapabilities:
    if path:
        try:
            with Path(path).open('rb') as evidence:
                raw = evidence.read(16_385)
            if len(raw) <= 16_384:
                return SiteDeploymentEvidence.model_validate_json(raw).capabilities(target, settings)
        except (OSError, ValidationError, ValueError):
            pass
    return SiteCapabilities()


@dataclass(frozen=True)
class PublishAccess:
    target: PublishTarget
    worker: PublishCapability | None
    revision: int = 0
    r2_account: str | None = None

    @property
    def configuration(self) -> list[str]:
        if self.worker is None:
            return ['发布进程尚未连接，请稍后重查。若持续离线，请在运行状态核对进程和连接凭据。']
        if self.revision!=self.worker.revision:
            return ['发布进程尚未确认当前服务配置修订。']
        if self.worker.target.base != self.target.base:
            return ['API 与发布进程的站点或 Bunny 库配置不一致。']
        if not self.worker.configured:
            if self.worker.missing:
                return ['发布进程缺少：'+name for name in self.worker.missing]
            return ['发布进程的站点、媒体配置或凭据不完整。']
        if self.target.site is None:
            return ['缺少有效的站点 HTTPS 地址。']
        return []

    @property
    def contract(self) -> list[str]:
        if self.worker is None or self.worker.target.base != self.target.base:
            return []
        if self.worker.protocol == 2:
            if self.worker.configured and not (self.worker.draft and self.worker.publication):
                return ['发布进程尚未加载视频发布接口。']
            return []
        return [reason for confirmed, reason in ((self.worker.draft, DRAFT_BLOCKER),
                (self.worker.download, DOWNLOAD_BLOCKER), (self.worker.publication, PUBLICATION_BLOCKER)) if not confirmed]

    @property
    def album_configuration(self) -> list[str]:
        if self.worker is None:
            return ['发布进程尚未连接，请稍后重查。若持续离线，请在运行状态核对进程和连接凭据。']
        if self.revision != self.worker.revision:
            return ['发布进程尚未确认当前服务配置修订。']
        if self.worker.target.site != self.target.site:
            return ['API 与发布进程的站点配置不一致。']
        if not self.worker.album_configured:
            if self.worker.album_missing:
                return ['发布进程缺少：' + name for name in self.worker.album_missing]
            return ['发布进程的站点、R2 图片配置或 Telegram 图片读取能力不完整。']
        if self.target.site is None:
            return ['缺少有效的站点 HTTPS 地址。']
        return []

    @property
    def album_contract(self) -> list[str]:
        return []

    @property
    def confirmed_url_routes(self) -> list[ImageRoutes]:
        if self.configuration or self.contract or (self.target.image_bucket, self.target.image_domain) != (
                self.worker.target.image_bucket, self.worker.target.image_domain):
            return []
        if not self.target.image_bucket or not self.target.image_domain or self.target.image_bucket == self.target.download_bucket:
            return []
        return sorted(self.worker.url_routes)

    def image_blockers(self, images: tuple[FrozenImage, ...], routes: ImageRoutes, *, album: bool = False) -> list[str]:
        matches = (self.worker is not None and self.worker.target.site == self.target.site) if album else (
            self.worker is not None and self.worker.target.base == self.target.base)
        if 'r2' not in routes or not matches:
            return []
        problems = []
        if any(i.mode == 'r2' and i.storage is None for i in images):
            if not self.worker.r2_credentials:
                problems.append('请在 R2 图片连接中保存 Access Key ID 和 Secret Access Key。')
            if self.r2_account and self.worker.r2_account != self.r2_account:
                problems.append('发布进程正在更新 R2 图片账户，请稍后重试。')
        if any(not all((image.bucket, image.domain, image.object_key, image.url))
               or (image.storage is None and (image.bucket == self.worker.target.download_bucket
                   or (image.bucket, image.domain) != (self.worker.target.image_bucket, self.worker.target.image_domain)))
               or (image.storage is not None and (image.storage.purpose != 'image_write'
                   or (image.storage.bucket,image.storage.domain)!=(image.bucket,image.domain)
                   or (image.storage.access=='gateway' and not image.storage.grant_id)
                   or (image.storage.access=='public' and image.storage.account==self.worker.r2_account
                       and image.bucket==self.worker.target.download_bucket)))
               for image in images if image.mode == 'r2'):
            problems.append('冻结图片的 R2 桶或展示域名与发布进程配置不一致。')
        if not album and routes not in self.worker.url_routes:
            problems.append('站点尚未核验当前封面与截图的图片组合。')
        return problems

    def album_snapshot_blockers(self, snapshot: FrozenAlbumSnapshot) -> list[str]:
        if self.worker and self.worker.target.site != self.target.site:
            return ['该版本冻结的发布站点与当前配置不一致。']
        if not site_version(snapshot.key.version):
            return ['冻结版本超出站点支持的版本范围。']
        if (snapshot.cover.storage is None
                and (snapshot.image_bucket, snapshot.image_domain) != (self.target.image_bucket, self.target.image_domain)):
            return ['该版本冻结的 R2 图片桶或展示域名与当前配置不一致。']
        return self.image_blockers(snapshot.images, ('r2', 'r2'), album=True)

    def snapshot_blockers(self, snapshot: FrozenSnapshot | FrozenAlbumSnapshot) -> list[str]:
        if is_album(snapshot):
            return self.album_snapshot_blockers(snapshot)
        if (snapshot.key.site, snapshot.bunny_library) != self.target.base:
            return ['该版本冻结的发布站点或 Bunny 库与当前配置不一致。']
        if self.worker and self.worker.protocol == 2 and snapshot.download_bucket and not self.worker.download:
            return ['旧任务使用历史原片下载接口，请保存新版本后按 Bunny 流程提交。']
        if snapshot.download_bucket and self.target.download_bucket != snapshot.download_bucket:
            return ['该版本冻结的私有原片桶与当前配置不一致。']
        if not snapshot.bunny_collection_id:
            return ['该历史版本没有冻结 Bunny 目录。请选择目录后保存并确认新版本。']
        if not site_version(snapshot.key.version):
            return ['冻结版本超出站点支持的版本范围。']
        if problem := price_blocker(snapshot.permission, snapshot.price):
            return [problem]
        if any(image.mode != snapshot.image_routes[1] for image in snapshot.gallery):
            return ['冻结截图的图片模式不一致。']
        return self.image_blockers((snapshot.cover, *snapshot.gallery), snapshot.image_routes)

    def allows(self, snapshot: FrozenSnapshot | FrozenAlbumSnapshot) -> bool:
        if is_album(snapshot):
            return not (self.album_configuration or self.album_contract or self.snapshot_blockers(snapshot))
        return not (self.configuration or self.contract or self.snapshot_blockers(snapshot))

    def allows_site_fence(self, snapshot: FrozenSnapshot) -> bool:
        return (not is_album(snapshot) and not self.configuration and self.worker.write_fence
                and snapshot.key.site == self.target.site)
