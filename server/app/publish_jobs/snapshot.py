"""Capture a confirmed draft and resolve routes without touching external storage."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Mapping, Sequence
from urllib.parse import quote
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..drafts import Draft, DraftSiteMetadata, Frame, FrameOrigin, PhotoOrigin, Route, attachment_id
from ..bunny import route_collection
from ..site_metadata import SiteMetadata

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
Checksum = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]
_PERMISSIONS = {'公开': 'FREE', '会员': 'VIP', '付费': 'PAY'}
_DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_UNSAFE_SEGMENT = re.compile(r'[\\%?#\x00-\x1f\x7f{}]')


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class SnapshotKey(FrozenModel):
    site: NonEmpty
    work_id: UUID
    version: PositiveInt  # server-side integer draft version, not the UI revision string


class Original(FrozenModel):
    """Immutable locator/version from the intake adapter, even if bytes are not cached yet."""

    ref: NonEmpty
    version: NonEmpty
    size: PositiveInt | None = None
    checksum: Checksum | None = None

    def pinned_by(self, origin: FrameOrigin) -> Original:
        if (self.version != origin.original_version or self.checksum not in (None, origin.original_sha256)
                or self.size not in (None, origin.original_size)):
            raise ValueError('截帧对应的原片版本已变化，请重新截取。')
        return Original(ref=self.ref, version=self.version, size=origin.original_size, checksum=origin.original_sha256)


class Storage(FrozenModel):
    account: str = Field(pattern='^[a-f0-9]{32}$')
    target_id: UUID
    bucket_id: UUID
    bucket: NonEmpty
    endpoint: NonEmpty
    domain: str | None = None
    access: Literal['gateway','public','private']
    purpose: Literal['original_write','image_write']
    ref: UUID
    generation: PositiveInt
    reader_ref: UUID | None = None
    reader_generation: PositiveInt | None = None
    grant_id: UUID | None = None


class FrozenWatermark(FrozenModel):
    stamp_attachment_id: UUID
    stamp_sha256: Checksum
    mode: Literal['corner', 'banner', 'tile', 'dual']
    anchor: Literal['tl', 'tc', 'tr', 'ml', 'mc', 'mr', 'bl', 'bc', 'br'] = 'br'
    size: int = Field(strict=True, ge=10, le=95)
    opacity: int = Field(strict=True, ge=5, le=100)
    angle: int = Field(strict=True, ge=-45, le=45)
    margin: int = Field(strict=True, ge=0, le=25)
    density: int = Field(strict=True, ge=2, le=5)


class Settings(FrozenModel):
    route_set_id: UUID | None = None
    storage: Storage | None = None
    image_targets: dict[str, Storage] = Field(default_factory=dict)
    publication_id: str | None = None
    download_bucket: NonEmpty | None = None
    image_account: str | None = None
    bunny_library: NonEmpty
    bunny_collections: dict[str, NonEmpty] = Field(default_factory=dict)
    work_root_template: str = 'works/{workId}'
    image_bucket: NonEmpty | None = None
    image_domain: str | None = None
    cover: Route = Field(default_factory=lambda: Route(mode='site', path=''))
    shots: Route = Field(default_factory=lambda: Route(mode='site', path=''))
    image_defaults_revision: int | None = None
    album_watermark: FrozenWatermark | None = None
    shot_watermark: FrozenWatermark | None = None
    single_cover_uses_shot_watermark: bool = True
    episode_cover_policy: Literal['collection', 'first_shot'] = 'collection'


class FrozenEpisode(FrozenModel):
    episode_id: UUID
    asset_id: str
    title: str
    number: PositiveInt
    original: Original
    object_key: str
    media_revision: Checksum | None = None


class FrozenImage(FrozenModel):
    storage: Storage | None = None
    role: Literal['cover', 'shot']
    position: int | None = None
    name: str | None = None
    image_id: UUID
    attachment_id: UUID
    extension: Literal['jpg', 'png', 'webp']
    webp_quality: int | None = Field(default=None, strict=True, ge=1, le=100)
    upload_directory: str | None = None
    upload_name: str | None = None
    frame_id: UUID | None = None
    episode_id: UUID | None = None
    asset_id: str | None = None
    ms: int | None = None
    origin: FrameOrigin | None = None
    mode: Literal['site', 'r2']
    directory: Literal['work', 'custom'] | None = None
    path_template: str
    bucket: str | None = None
    domain: str | None = None
    object_key: str | None = None
    url: str | None = None
    watermark: FrozenWatermark | None = None

    @property
    def step_subject(self) -> str:
        return 'cover' if self.role == 'cover' else str(self.image_id)


class FrozenSnapshot(FrozenModel):
    kind: Literal['video'] = 'video'
    storage: Storage | None = None
    route_set_id: UUID | None = None
    key: SnapshotKey
    title: str
    note: str
    permission: Literal['FREE', 'VIP', 'PAY']
    source_updated_on: date | None
    price: Decimal | None = None
    metadata_json: str  # immutable canonical JSON for the validated site metadata
    work_root: str
    download_bucket: str | None = None
    image_account: str | None = None
    image_bucket: str | None = None
    image_domain: str | None = None
    bunny_library: str
    bunny_collection_id: str | None = None  # old persisted jobs may have no route
    episodes: tuple[FrozenEpisode, ...]
    cover: FrozenImage
    gallery: tuple[FrozenImage, ...]
    compose_cover: bool = False
    image_defaults_revision: int | None = None
    episode_cover_policy: Literal['collection', 'first_shot'] = 'collection'

    @property
    def source_key(self) -> str:
        return f'workbench:{self.key.work_id}'

    @property
    def metadata(self) -> dict:
        return SiteMetadata.model_validate_json(self.metadata_json).model_dump(exclude_none=True, mode='json')

    @property
    def site_metadata(self) -> dict:
        fields = self.metadata
        auxiliary = fields.pop('auxiliary', None)
        fields = {key: [str(item) for item in ids] for key, ids in fields.items()}
        if auxiliary is not None:
            fields['auxiliary'] = {key: [str(item) for item in ids] for key, ids in auxiliary.items()}
        if self.price is not None:
            fields['price'] = float(self.price)
        return fields

    @property
    def image_routes(self) -> tuple[Literal['site', 'r2'], Literal['site', 'r2']]:
        return self.cover.mode, self.gallery[0].mode if self.gallery else 'site'


class FrozenAlbumSnapshot(FrozenModel):
    """已确认相册版本的冻结输入；相机图片全部走公开 R2 对象。"""

    kind: Literal['album'] = 'album'
    key: SnapshotKey
    storage: Storage | None = None
    title: str
    description: str = ''
    person_ids: tuple[str, ...] = Field(min_length=1, max_length=50)
    published_at: str | None = None
    force_noindex: bool = False
    make_public: bool = True
    images: tuple[FrozenImage, ...] = Field(min_length=1, max_length=500)
    cover_index: int = Field(ge=0, le=499)
    image_account: str | None = None
    image_bucket: str | None = None
    image_domain: str | None = None
    image_defaults_revision: int | None = None
    route_set_id: UUID | None = None
    work_root: str = ''

    @property
    def source_key(self) -> str:
        return f'workbench-album-{self.key.work_id}'

    @property
    def cover(self) -> FrozenImage:
        return self.images[self.cover_index]

    @property
    def gallery(self) -> tuple[FrozenImage, ...]:
        return tuple(image for index, image in enumerate(self.images) if index != self.cover_index)

    @property
    def episodes(self) -> tuple[()]:
        return ()

    @property
    def download_bucket(self) -> None:
        return None

    @property
    def image_routes(self) -> tuple[Literal['r2'], Literal['r2']]:
        return ('r2', 'r2')


def is_album(snapshot) -> bool:
    return getattr(snapshot, 'kind', 'video') == 'album'


def snapshot_images(snapshot):
    """按冻结顺序返回全部图片：相册为有序列表，视频为封面加图集。"""
    return snapshot.images if is_album(snapshot) else (snapshot.cover, *snapshot.gallery)


def episode_cover_urls(snapshot: FrozenSnapshot, cover_url: str, gallery_urls: Sequence[str]) -> dict[str, str]:
    """按合集分集封面策略计算每集封面地址；仅多集合集且策略为 first_shot 时下发分集独立封面。"""
    if len(snapshot.episodes) <= 1 or snapshot.episode_cover_policy != 'first_shot':
        return {}
    first_by_ep: dict[str, str] = {}
    for image, url in zip(snapshot.gallery, gallery_urls, strict=True):
        if image.episode_id is None or not url:
            continue
        key = str(image.episode_id)
        if key not in first_by_ep:
            first_by_ep[key] = url
    return {str(ep.episode_id): first_by_ep.get(str(ep.episode_id), cover_url) for ep in snapshot.episodes}


def _path(template: str, work_id: UUID, episode_id: UUID | None = None) -> str:
    resolved = template.replace('{workId}', str(work_id))
    if episode_id is not None:
        resolved = resolved.replace('{episodeId}', str(episode_id))
    if any(not part.strip() or part.strip() in {'.', '..'} or _UNSAFE_SEGMENT.search(part)
           for part in resolved.split('/')):
        raise ValueError('R2 path has an empty, unsafe or unresolved segment')
    return resolved


def validate_image_route_template(route: Route) -> None:
    if '\x00' in route.path or any(0xD800 <= ord(char) <= 0xDFFF for char in route.path):
        raise ValueError('图片路径包含无效字符。')
    legacy_work = route.directory is None and route.quality is None and route.mode == 'site' and not route.path
    if route.directory != 'work' and not legacy_work:
        if route.quality is None:
            if route.mode == 'r2':
                example = UUID(int=0)
                try:
                    _path(route.path, example, example)
                except ValueError:
                    raise ValueError('R2 路径须为相对目录，路径段不可为空，仅支持 {workId} 和 {episodeId} 变量。') from None
        else:
            custom_image_directory(route.path, UUID(int=0))


def fixed_directory(value: str) -> str:
    for segment in value.split('/'):
        if segment in ('.', '..') or not re.fullmatch(r'[A-Za-z0-9._-]+', segment):
            raise ValueError('请填写相对图片目录，例如 images/posts。')
    return value


def _validate_custom_prefix(value: str) -> str:
    if '{episodeId}' in value:
        raise ValueError('图片目录不支持 {episodeId}，请只使用 {workId} 或固定前缀。')
    for segment in value.split('/'):
        if segment in ('.', '..') or not re.fullmatch(r'(?:(?:[A-Za-z0-9._-]+)|\{workId\})+', segment):
            raise ValueError('图片目录每段只能使用字母、数字、点、下划线和短横线，或使用 {workId}。')
    return value


def custom_image_directory(value: str, work_id: UUID) -> str:
    _validate_custom_prefix(value)
    return fixed_directory(value.replace('{workId}', str(work_id)))


def image_directory(route: Route, work_id: UUID, root: str, episode_id: UUID | None, *,
                    follow_work: bool | None = None) -> str:
    """Resolve the shared folder for one work's cover and screenshots."""
    if (route.directory == 'work' if follow_work is None else follow_work):
        return fixed_directory(root)
    if route.quality is None:
        prefix = _path(route.path, work_id, episode_id)
        if route.mode == 'site':
            fixed_directory(prefix)
        return prefix if '{workId}' in route.path else f'{prefix}/w-{work_id}'
    prefix = custom_image_directory(route.path, work_id)
    # A custom prefix still nests each work so cover.webp never replaces another work's cover.
    return prefix if '{workId}' in route.path else f'{prefix}/w-{work_id}'


def image_domain(value: str | None) -> str:
    if not value or value != value.strip():
        raise ValueError('R2 图片需要公开的 HTTPS 展示域名。')
    if value.startswith('https://'):
        value = value.removeprefix('https://')
    try:
        domain = value.encode('idna').decode('ascii').lower()
    except UnicodeError as exc:
        raise ValueError('R2 图片展示域名无效。') from exc
    labels = domain.split('.')
    if (len(domain) > 253 or len(labels) < 2 or labels[-1].isdigit()
            or any(not _DNS_LABEL.fullmatch(label) for label in labels)):
        raise ValueError('R2 图片展示域名须为纯主机名，可带 https://。')
    return domain


def r2_bucket(value: str | None) -> str | None:
    return value if value and 3 <= len(value) <= 63 and _DNS_LABEL.fullmatch(value) else None


def _image(*, role: Literal['cover', 'shot'], image_id: UUID, attachment: str, route: Route, work_id: UUID,
           root: str, settings: Settings, frame: Frame | None = None, position: int | None = None,
           name: str | None = None, original: Original | None = None,
           origin: FrameOrigin | None = None, watermark: FrozenWatermark | None = None) -> FrozenImage:
    att_id = attachment_id(attachment)
    extension = attachment.rsplit('.', 1)[1]
    episode_id = frame.episode if frame else None
    info = dict(role=role, image_id=image_id, attachment_id=att_id, extension=extension, position=position, name=name,
                frame_id=frame.id if frame else None, episode_id=episode_id, asset_id=frame.asset if frame else None,
                ms=frame.ms if frame else None, origin=origin, mode=route.mode, path_template=route.path,
                watermark=watermark)
    if settings.download_bucket is None:
        # 同一作品的封面和截图放在同一个目录；封面固定 cover.webp，截图带内容版本避免覆盖旧图。
        follow = route.directory == 'work' or (route.quality is None and route.mode == 'site' and not route.path)
        prefix = image_directory(route, work_id, root, episode_id, follow_work=follow)
        quality = route.quality or 82
        wm_part = f':{sha256(watermark.model_dump_json().encode()).hexdigest()[:12]}' if watermark is not None else ''
        revision = sha256(f'{att_id}:{quality}:webp-2{wm_part}'.encode()).hexdigest()[:20]
        name = 'cover.webp' if role == 'cover' else f'shot-{image_id}-{revision}.webp'
        info.update(extension='webp', webp_quality=quality, upload_directory=prefix, upload_name=name,
                    directory='work' if follow else 'custom')
        if route.mode == 'site':
            if not prefix.startswith('media/'):
                info['upload_directory'] = 'media/' + prefix
            return FrozenImage(**info)
        target = settings.image_targets.get(role)
        bucket = target.bucket if target else r2_bucket(settings.image_bucket)
        if not bucket or (target and (target.purpose != 'image_write' or target.access != 'public')):
            raise ValueError('请选择可公开读取的 R2 图片桶。')
        domain = image_domain(target.domain if target else settings.image_domain)
        key = f'{prefix}/{name}'
        url = f'https://{domain}/' + quote(key, safe='/')
        if len(key.encode()) > 1024 or len(url) > 2048:
            raise ValueError('R2 图片路径过长。')
        return FrozenImage(**info, bucket=bucket, domain=domain, object_key=key, url=url, storage=target)
    if route.mode == 'site':
        return FrozenImage(**info)

    target = settings.image_targets.get(role)
    if settings.storage and not target:
        raise ValueError('缺少冻结图片目标。')
    if target:
        if target.purpose != 'image_write' or target.access == 'private' or (target.access != 'gateway' and
                (target.account,target.bucket) == (settings.storage.account,settings.download_bucket)):
            raise ValueError('图片目标访问方式不匹配。')
    elif not r2_bucket(settings.image_bucket) or settings.image_bucket == settings.download_bucket:
        raise ValueError('公开图片需要有效且独立于私有原片的 R2 桶。')
    domain = image_domain(target.domain if target else settings.image_domain)
    directory = route.directory or 'custom'
    if directory == 'work':
        prefix = f'{root}/cover' if role == 'cover' else f'{root}/episodes/{episode_id}/screenshots'
    else:
        prefix = _path(route.path, work_id, episode_id)
    # Attachment UUID identifies the image revision; include source revision/time for derived images.
    # The draft version and display positions are intentionally not part of the object name.
    image_version = str(att_id)
    if frame and frame.source == 'frame':
        if original is None:
            raise ValueError('图片来源素材缺少已登记的版本。')
        version = origin.original_sha256 if origin else original.version
        image_version = sha256(f'{att_id}:{frame.asset}:{version}:{frame.ms}'.encode()).hexdigest()
    key = f'{prefix}/{role}-{image_id}-{image_version}.{extension}'
    url = f'https://{domain}/' + '/'.join(quote(part, safe='') for part in key.split('/'))
    if target and target.access == 'gateway':
        if not target.reader_ref or not settings.publication_id:
            raise ValueError('图片代理尚未核验。')
        key = f'images/{work_id}/{key}'
        gid = uuid5(target.reader_ref, f'{settings.publication_id}/{target.target_id}/{key}')
        target = target.model_copy(update={'grant_id':gid})
        url = f'https://{domain}/images/{gid.hex}'
    if len(key.encode()) > 1024 or len(url)>2048:
        raise ValueError('R2 对象路径或地址过长。')
    return FrozenImage(**info, directory=directory, bucket=target.bucket if target else settings.image_bucket,
                       storage=target, domain=domain, object_key=key, url=url)


def resolve_images(draft: Draft, originals: Mapping[str, Original], settings: Settings,
                   origins: Mapping[UUID, FrameOrigin] | None = None, *, awaiting_originals: bool = False):
    """预检与冻结共用目标解析，逐图保留路由错误。"""
    root = _path(settings.work_root_template, draft.id)
    if settings.download_bucket is None:
        route = draft.bunny_route
        collection = settings.bunny_collections.get(draft.bunnyPersonId) if draft.bunnyPersonId else None
        if route and route.library == settings.bunny_library:
            collection = str(route.id)
        if collection:
            root = f'c-{collection}/w-{draft.id}'
    cover_route = draft.routes.cover if draft.routes and draft.routes.cover else settings.cover
    shot_route = draft.routes.shots if draft.routes and draft.routes.shots else settings.shots
    entries = []
    if draft.compose_cover and draft.frames:
        # 站点托管的截图随草稿上传，首图只用作取得截图地址前的临时封面。
        first = draft.frames[0]
        entries.append(('cover', first.id, first.image, Route(mode='site', path=''), first, None, '憋佬仔斜切封面'))
    elif draft.cover:
        cover_frame = next((f for f in draft.frames if f.id == draft.cover.frameId), None)
        cover_id = draft.cover.id or (cover_frame.id if cover_frame else (draft.cover.photoId if not draft.cover.image else attachment_id(draft.cover.image)))
        entries.append(('cover', cover_id, draft.cover.image, cover_route, cover_frame, None, draft.cover.name))
    entries.extend(('shot', f.id, f.image, shot_route, f, position, f.name) for position, f in enumerate(draft.frames, 1))
    known = dict(originals)
    for role, image_id, attachment, route, frame, position, name in entries:
        try:
            if frame and not attachment and frame.source == 'frame' and frame.originId is None:
                validate_image_route_template(route)
                yield None, {'id': 'cover' if role == 'cover' else str(image_id), 'imageId': str(image_id),
                             'position': position, 'mode': route.mode, 'pendingFrame': True,
                             'blocker': '时间点已保存，等待后台截帧。'}
                continue
            if not attachment and ((frame and frame.source == 'photo') or (role == 'cover' and draft.cover and draft.cover.photoId is not None)):
                validate_image_route_template(route)
                yield None, {'id': 'cover' if role == 'cover' else str(image_id), 'imageId': str(image_id),
                             'position': position, 'mode': route.mode, 'pendingFrame': True,
                             'blocker': '图片原图已登记，等待后台拉取。'}
                continue
            origin = (origins or {}).get(frame.originId) if frame and frame.originId else None
            original = known.get(frame.asset) if frame else None
            if frame and frame.originId is not None:
                if origin is None or origin.id != frame.originId or not origin.matches(frame):
                    raise ValueError('找不到与图片一致的服务端截帧记录。')
                if original is None and not awaiting_originals:
                    raise ValueError('截图来源素材缺少已登记的版本。')
                if original is not None:
                    known[frame.asset] = original.pinned_by(origin)
            if draft.skipWatermark:
                img_watermark = None
            elif role == 'cover':
                synthesized = bool(draft.cover and draft.cover.synthesized)
                img_watermark = None if synthesized else (settings.shot_watermark if settings.single_cover_uses_shot_watermark else None)
            else:
                img_watermark = settings.shot_watermark
            yield _image(role=role, image_id=image_id, attachment=attachment, route=route, work_id=draft.id,
                         root=root, settings=settings, frame=frame, position=position, name=name,
                         original=original, origin=origin, watermark=img_watermark), None
        except ValueError as exc:
            yield None, {'id': 'cover' if role == 'cover' else str(image_id), 'imageId': str(image_id),
                         'position': position, 'mode': route.mode, 'blocker': str(exc)}


def resolve_album_images(draft: Draft, settings: Settings):
    """解析相册每张图片的公开 R2 路由；相册固定使用封面去向且必须在同一目录。"""
    root = f'albums/{draft.id}'
    route = draft.routes.cover if draft.routes and draft.routes.cover else settings.cover
    cover_index = draft.coverIndex if draft.coverIndex is not None else 0
    for index, photo in enumerate(draft.photos):
        role = 'cover' if index == cover_index else 'shot'
        try:
            if route.mode != 'r2':
                raise ValueError('相册图片须发布到 Cloudflare R2，请先在「图片设置」将封面去向选择为 Cloudflare R2。')
            validate_image_route_template(route)
            if cover_index >= len(draft.photos):
                raise ValueError('封面索引超出图片列表范围。')
            target = settings.image_targets.get('cover')
            if target is not None:
                if target.purpose != 'image_write' or target.access != 'public':
                    raise ValueError('相册图片需要可公开读取的 R2 图片桶。')
                bucket = target.bucket
                domain = image_domain(target.domain)
            else:
                bucket = r2_bucket(settings.image_bucket)
                if not bucket or bucket == settings.download_bucket:
                    raise ValueError('请选择独立且可公开读取的 R2 图片桶。')
                domain = image_domain(settings.image_domain)
            if not photo.image:
                yield None, {'id': 'cover' if index == cover_index else str(photo.id), 'imageId': str(photo.id),
                             'position': None if role == 'cover' else index + 1, 'mode': route.mode,
                             'pendingFrame': True, 'blocker': '相册图片原图等待后台拉取。'}
                continue
            att_id = attachment_id(photo.image)
            extension = photo.image.rsplit('.', 1)[1]
            follow = route.directory == 'work' or (route.quality is None and route.mode == 'site' and not route.path)
            prefix = (fixed_directory(root) if follow
                      else fixed_directory(image_directory(route, draft.id, root, None, follow_work=False)))
            quality = route.quality or 82
            img_watermark = None if draft.skipWatermark else settings.album_watermark
            wm_part = f':{sha256(img_watermark.model_dump_json().encode()).hexdigest()[:12]}' if img_watermark is not None else ''
            revision = sha256(f'{att_id}:{quality}:webp-2{wm_part}'.encode()).hexdigest()[:20]
            if role == 'cover':
                upload_directory = f'{prefix}/c-{revision[:8]}'
                upload_name = 'cover.webp'
            else:
                upload_directory = prefix
                upload_name = f'img-{photo.id}-{revision}.webp'
            key = f'{upload_directory}/{upload_name}'
            url = f'https://{domain}/' + quote(key, safe='/')
            if len(key.encode()) > 1024 or len(url) > 2048:
                raise ValueError('R2 图片路径过长。')
            yield FrozenImage(role=role, image_id=photo.id, attachment_id=att_id, extension='webp',
                              position=None if role == 'cover' else index + 1, name=photo.name, mode='r2',
                              directory='work' if follow else 'custom', path_template=route.path,
                              webp_quality=quality, upload_directory=upload_directory, upload_name=upload_name,
                              bucket=bucket, domain=domain, object_key=key, url=url, storage=target,
                              asset_id=photo.asset, watermark=img_watermark), None
        except ValueError as exc:
            yield None, {'id': 'cover' if index == cover_index else str(photo.id), 'imageId': str(photo.id),
                         'position': None if role == 'cover' else index + 1, 'mode': route.mode,
                         'blocker': str(exc)}


def freeze_album(key: SnapshotKey, draft: Draft, settings: Settings,
                 photo_origins: Mapping[UUID, PhotoOrigin] | None = None, *, make_public: bool = True) -> FrozenAlbumSnapshot:
    draft = Draft.model_validate(draft.doc())
    if draft.mode != 'album':
        raise ValueError('只有相册草稿可以确认相册发布。')
    if not draft.photos:
        raise ValueError('相册至少需要一张图片。')
    if len(draft.photos) > 500:
        raise ValueError('相册最多支持 500 张图片。')
    title = draft.title.strip()
    if not title or len(title) > 200:
        raise ValueError('相册标题须为 1 到 200 个字符。')
    description = draft.note.strip()
    if len(description) > 20000:
        raise ValueError('相册简介最多 20000 个字符。')
    person_ids = [str(person) for person in (draft.metadata.personIds if draft.metadata else ()) or ()]
    if not person_ids:
        raise ValueError('相册至少需要选择一位博主。')
    if len(set(person_ids)) > 50:
        raise ValueError('相册最多选择 50 位博主。')
    origins = photo_origins or {}
    images = []
    for photo, (image, problem) in zip(draft.photos, resolve_album_images(draft, settings), strict=True):
        if problem is not None:
            raise ValueError(problem['blocker'])
        origin = origins.get(photo.id)
        if origin is None or origin.attachment_id != image.attachment_id or str(origin.asset_id) != photo.asset:
            raise ValueError('相册图片须先通过 Telegram 原图接口拉取并登记为附件。')
        images.append(image)
    cover_index = draft.coverIndex if draft.coverIndex is not None else 0
    if cover_index >= len(images):
        raise ValueError('封面索引超出图片列表范围。')
    cover = images[cover_index]
    target = cover.storage
    return FrozenAlbumSnapshot(
        key=key, title=title, description=description, person_ids=tuple(dict.fromkeys(person_ids)),
        published_at=draft.publishedAt, force_noindex=bool(draft.forceNoindex), images=tuple(images),
        make_public=bool(make_public),
        cover_index=cover_index, work_root=f'albums/{key.work_id}',
        image_account=target.account if target else settings.image_account,
        image_bucket=(r2_bucket(settings.image_bucket) if settings.image_bucket else (cover.bucket if target else None)),
        image_domain=(settings.image_domain if settings.image_domain else (cover.domain if target else None)),
        image_defaults_revision=settings.image_defaults_revision, route_set_id=settings.route_set_id)


def price_blocker(permission: str, price: Decimal | None) -> str | None:
    if permission in ('付费', 'PAY') and price is None:
        return '付费作品需要先在草稿站点元数据中保存有效价格。'
    return None


def freeze(key: SnapshotKey, draft: Draft, originals: Mapping[str, Original], settings: Settings,
           metadata: Mapping | None, *, origins: Mapping[UUID, FrameOrigin] | None = None) -> FrozenSnapshot:
    # Draft editing models are mutable; revalidate at the confirmation boundary.
    draft = Draft.model_validate(draft.doc())
    if draft.mode == 'album':
        raise ValueError('相册草稿请使用相册冻结。')
    collection = draft.direct_collection(settings.bunny_library)
    if draft.bunnyPersonId:
        collection = route_collection(draft.bunnyPersonId, settings.bunny_collections)
    site_metadata = draft.metadata if draft.metadata is not None else DraftSiteMetadata.model_validate(metadata or {})
    if problem := price_blocker(draft.permission, site_metadata.price):
        raise ValueError(problem)
    if problem := draft.compose_cover_problem():
        raise ValueError(problem)
    if not draft.cover and not draft.compose_cover:
        raise ValueError('choose a cover before confirming publication')
    if any(e.asset not in originals for e in draft.episodes):
        raise ValueError('each episode needs a pinned original locator and version')
    images = []
    pinned = dict(originals)
    for image, problem in resolve_images(draft, originals, settings, origins):
        if problem is not None:
            raise ValueError(problem['blocker'])
        images.append(image)
        if origin := image.origin:
            asset_id = str(origin.asset_id)
            pinned[asset_id] = pinned[asset_id].pinned_by(origin)
    root = _path(settings.work_root_template, key.work_id)
    if settings.download_bucket is None and collection:
        root = f'c-{collection}/w-{key.work_id}'
    episodes = []
    for number, e in enumerate(draft.episodes, 1):
        original = pinned[e.asset]
        media_revision = original.checksum
        identity = f'{e.asset}:{original.version}'
        if media_revision is not None:
            identity = f'{identity}:{media_revision}'
        fingerprint = sha256(identity.encode()).hexdigest()
        episodes.append(FrozenEpisode(episode_id=e.id, asset_id=e.asset, title=e.title if e.title.strip() or draft.mode != 'single' else draft.title, number=number, original=original,
                                      object_key=f'{root}/episodes/{e.id}/original-{fingerprint}' if settings.download_bucket else '',
                                      media_revision=media_revision))
    cover, *gallery = images
    return FrozenSnapshot(key=key, storage=settings.storage, route_set_id=settings.route_set_id,
                          title=draft.title, note=draft.note, permission=_PERMISSIONS[draft.permission],
                          source_updated_on=date.fromisoformat(draft.date) if draft.date else None,
                          price=site_metadata.price,
                          metadata_json=site_metadata.model_dump_json(exclude_none=True, exclude={'price'}),
                          work_root=root, download_bucket=settings.download_bucket, image_account=settings.image_account,
                          image_bucket=r2_bucket(settings.image_bucket), image_domain=settings.image_domain,
                          bunny_library=settings.bunny_library,
                          bunny_collection_id=collection,
                          episodes=tuple(episodes), cover=cover, gallery=gallery, compose_cover=draft.compose_cover,
                          image_defaults_revision=settings.image_defaults_revision,
                          episode_cover_policy=settings.episode_cover_policy)
