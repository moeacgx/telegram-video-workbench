"""Draft document shape (mirrors src/model.ts Draft) and its mapping to / from table rows.

The mapping is pure so the round trip can be tested without a database.
"""
from __future__ import annotations

import re
import uuid
from datetime import date as Date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .site_metadata import SiteId, SiteMetadata

# 草稿通过 JSON 交给浏览器，毫秒值须可由 JavaScript 整数精确往返。
MAX_FRAME_MS = 2**53 - 1
ASSET = r'^[A-Za-z0-9_-]{1,64}$'
_UUID = r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}'
SLOT = re.compile(rf'^(collection(?::{_UUID})?|album:{_UUID}|single:([A-Za-z0-9_-]{{1,64}}))$')
ATTACHMENT_URL = re.compile(
    r'^/api/attachments/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.(jpg|png|webp)$'
)
EXT = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp'}


def attachment_url(att_id: uuid.UUID | str, media_type: str) -> str:
    return f'/api/attachments/{att_id}.{EXT[media_type]}'


def attachment_id(url: str) -> uuid.UUID:
    match = ATTACHMENT_URL.match(url)
    if not match:
        raise ValueError('图片须先上传为附件；草稿只能引用 /api/attachments/<id>.<ext>，不能内嵌 data URL。')
    return uuid.UUID(match.group(1))


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Route(_Strict):
    mode: Literal['site', 'r2']
    path: str = Field(max_length=300)
    targetId: uuid.UUID | None = None
    quality: int | None = Field(default=None, strict=True, ge=1, le=100)
    # Absent means a legacy override; the client reads it as 'custom'. Kept absent on round trip.
    directory: Literal['work', 'custom'] | None = None

    @model_validator(mode='after')
    def check_target(self):
        if self.mode == 'site' and self.targetId is not None:
            raise ValueError('站点图片不能指定 R2 目标。')
        return self


class BunnyRoute(_Strict):
    library: str = Field(pattern=r'^(?:[1-9][0-9]{0,18}|mock-library)$')
    id: uuid.UUID


class Routes(_Strict):
    cover: Route | None = None
    shots: Route | None = None
    bunny: BunnyRoute | None = None


class Episode(_Strict):
    id: uuid.UUID
    asset: str = Field(pattern=ASSET)
    title: str = Field(max_length=300)


class Frame(_Strict):
    id: uuid.UUID
    episode: uuid.UUID
    asset: str = Field(pattern=ASSET)
    ms: int | None = Field(default=None, strict=True, ge=0, le=MAX_FRAME_MS)
    image: str
    originId: uuid.UUID | None = None
    source: Literal['frame', 'upload', 'photo'] = 'frame'
    name: str | None = Field(default=None, max_length=300)
    photoId: uuid.UUID | None = None

    @model_validator(mode='after')
    def _source(self):
        if self.source == 'upload':
            if not self.image or self.ms is not None or self.originId is not None or self.photoId is not None:
                raise ValueError('手传图片必须引用独立附件，不得包含时间点或截帧出处。')
        elif self.source == 'photo':
            if self.ms is not None or self.originId is not None or self.photoId is None:
                raise ValueError('Telegram 图片须引用图片 ID，不得包含时间点或截帧出处。')
        elif self.ms is None or self.name is not None or self.photoId is not None:
            raise ValueError('截帧图片需要真实时间点，不能声明手传文件名。')
        return self


class FrameOrigin(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    id: uuid.UUID
    asset_id: uuid.UUID
    original_version: str
    original_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    original_size: int = Field(gt=0)
    ms: int = Field(ge=0, le=MAX_FRAME_MS)
    attachment_id: uuid.UUID
    image_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='after')
    def _original_version(self):
        if self.original_version != f'intake:{self.asset_id}':
            raise ValueError('截帧记录的原片版本与素材不一致。')
        return self

    def matches(self, frame: Frame) -> bool:
        return (str(self.asset_id), self.ms, attachment_url(self.attachment_id, 'image/jpeg')) == (
            frame.asset, frame.ms, frame.image)


class PhotoOrigin(BaseModel):
    """One verified Telegram photo original stored as an immutable attachment."""

    model_config = ConfigDict(extra='ignore', frozen=True)
    id: uuid.UUID
    asset_id: uuid.UUID
    attachment_id: uuid.UUID
    original_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    original_size: int = Field(gt=0)
    source_photo_id: int | None = None


class Cover(_Strict):
    name: str = Field(max_length=300)
    image: str
    id: uuid.UUID | None = None
    frameId: uuid.UUID | None = None
    photoId: uuid.UUID | None = None
    synthesized: bool | None = Field(default=None, strict=True)


class AutoCoverPlan(_Strict):
    layout: Literal['split', 'comic-hero', 'polaroid', 'auto', 'diagonal'] = 'split'
    ratio: Literal['16:9', '3:4', '4:3'] = '16:9'
    accent: str = Field(default='#ff8fb8', pattern=r'^#[0-9a-fA-F]{6}$')
    gap: int = Field(default=10, strict=True, ge=0, le=28)
    radius: int = Field(default=12, strict=True, ge=0, le=28)
    overlayUrl: str | None = None
    underHeroWatermarkUrl: str | None = None
    presetName: str | None = Field(default=None, max_length=60)

    @model_validator(mode='after')
    def _check_urls(self):
        if self.overlayUrl:
            attachment_id(self.overlayUrl)
        if self.underHeroWatermarkUrl:
            attachment_id(self.underHeroWatermarkUrl)
        return self


class DraftPhoto(_Strict):
    id: uuid.UUID
    asset: str = Field(pattern=ASSET)
    image: str
    name: str | None = Field(default=None, max_length=300)


class DraftSiteMetadata(SiteMetadata):
    # 与站点 Decimal(12, 2) 同精度，沿用草稿已有的 JSON 字段保存。
    price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)


class Draft(_Strict):
    id: uuid.UUID
    mode: Literal['single', 'collection', 'album'] | None = None
    revision: str | None = Field(default=None, max_length=100)
    routes: Routes | None = None
    metadata: DraftSiteMetadata | None = None
    bunnyPersonId: SiteId | None = None
    title: str = Field(max_length=300)
    note: str = Field(default='', max_length=20000)
    date: str = Field(default='', pattern=r'^(\d{4}-\d{2}-\d{2})?$')
    permission: Literal['公开', '会员', '付费']
    episodes: list[Episode] = Field(default_factory=list, max_length=50)
    frames: list[Frame] = Field(default_factory=list, max_length=200)
    photos: list[DraftPhoto] = Field(default_factory=list, max_length=500)
    coverIndex: int | None = Field(default=None, strict=True, ge=0, le=499)
    publishedAt: str | None = None
    forceNoindex: bool | None = Field(default=None, strict=True)
    skipWatermark: bool | None = Field(default=None, strict=True)
    mergeEpisodes: bool | None = Field(default=None, strict=True)
    fixedGalleryOrder: bool | None = None
    cover: Cover | None = None
    autoCover: AutoCoverPlan | None = None

    @property
    def compose_cover(self) -> bool:
        return self.autoCover is not None and self.autoCover.layout == 'split'

    def compose_cover_problem(self) -> str | None:
        if self.compose_cover and len(self.frames) < 5:
            return '憋佬仔斜切封面至少需要 5 张截图，请补充截图或改用单图封面。'
        return None

    @field_validator('publishedAt')
    @classmethod
    def _published(cls, value: str | None):
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            raise ValueError('定时公开时间格式无效。') from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError('定时公开时间需要包含时区。')
        return value

    @property
    def bunny_route(self) -> BunnyRoute | None:
        return self.routes.bunny if self.routes else None

    def direct_collection(self, library: str) -> str | None:
        route = self.bunny_route
        if not route:
            return None
        if route.library != library:
            raise ValueError('Bunny 视频库已更换，请在「发布选项」重新选择合集。')
        return str(route.id)

    @model_validator(mode='after')
    def _consistent(self) -> 'Draft':
        if self.bunny_route and self.bunnyPersonId:
            raise ValueError('请选择一个 Bunny 去向，直接指定合集或使用人物绑定。')
        if not self.title.strip():
            raise ValueError('标题不能为空')
        if self.date:
            Date.fromisoformat(self.date)
        if len({p.id for p in self.photos}) != len(self.photos):
            raise ValueError('图片 ID 重复')
        for photo in self.photos:
            if photo.image:
                attachment_id(photo.image)
        if self.mode == 'album':
            if self.episodes or self.frames:
                raise ValueError('相册草稿不能包含视频分集或截图。')
            if self.cover is not None:
                raise ValueError('相册封面由图片列表的封面选择决定。')
            if self.autoCover is not None:
                raise ValueError('相册草稿不支持自动封面合成。')
            if self.mergeEpisodes:
                raise ValueError('相册草稿不支持合并视频。')
            if self.coverIndex is not None and self.photos and self.coverIndex >= len(self.photos):
                raise ValueError('封面索引超出图片列表范围。')
        elif not self.episodes:
            raise ValueError('作品草稿至少需要一个分集')
        episodes = {e.id: e for e in self.episodes}
        if len(episodes) != len(self.episodes):
            raise ValueError('分集 ID 重复')
        if len({f.id for f in self.frames}) != len(self.frames):
            raise ValueError('截图 ID 重复')
        photos = {p.id: p for p in self.photos}
        for frame in self.frames:
            episode = episodes.get(frame.episode)
            if episode is None:
                raise ValueError(f'截图 {frame.id} 指向不存在的分集')
            if frame.source == 'photo':
                photo = photos.get(frame.photoId)
                if photo is None or photo.asset != frame.asset or photo.image != frame.image:
                    raise ValueError('Telegram 图片须与本草稿登记的图片一致。')
            elif episode.asset != frame.asset:
                raise ValueError(f'截图 {frame.id} 的素材与所属分集不一致')
            if frame.image:
                attachment_id(frame.image)
            elif frame.originId is not None:
                raise ValueError('待截帧时间点不能指定出处。')
        if self.cover:
            if self.cover.frameId:
                frame = next((f for f in self.frames if f.id == self.cover.frameId), None)
                if frame is None:
                    raise ValueError('封面引用的截图不在本草稿中')
                if frame.image != self.cover.image:
                    raise ValueError('截图封面的图片必须与所选截图一致')
            else:
                if self.cover.photoId is not None:
                    photo = photos.get(self.cover.photoId)
                    if photo is None or photo.image != self.cover.image:
                        raise ValueError('Telegram 图片封面须与本草稿登记的图片一致。')
                    if self.cover.image:
                        attachment_id(self.cover.image)
                else:
                    attachment_id(self.cover.image)
        return self

    def doc(self) -> dict[str, Any]:
        doc = self.model_dump(mode='json', exclude_none=True)
        if not doc.get('photos'):
            doc.pop('photos', None)
        if not doc.get('episodes'):
            doc.pop('episodes', None)
        for frame in doc['frames']:
            if frame.get('source') == 'upload':
                frame['ms'] = None
        return doc


def check_slot(slot: str, draft: Draft) -> None:
    match = SLOT.match(slot)
    if not match:
        raise ValueError('草稿槽位须为 collection、collection:<作品ID>、album:<作品ID> 或 single:<素材ID>')
    mode = 'album' if slot.startswith('album:') else 'single' if slot.startswith('single:') else 'collection'
    if draft.mode is not None and draft.mode != mode:
        raise ValueError('作品模式与草稿槽位不一致。')
    draft.mode = mode
    if slot.startswith('collection:') and slot != f'collection:{draft.id}':
        raise ValueError('合集地址与作品 ID 不符。')
    if slot.startswith('album:') and slot != f'album:{draft.id}':
        raise ValueError('相册地址与作品 ID 不符。')
    if mode == 'album' and (draft.episodes or draft.frames):
        raise ValueError('相册草稿不能包含视频分集或截图。')
    asset = match.group(2)
    if asset and (len(draft.episodes) != 1 or draft.episodes[0].asset != asset):
        raise ValueError('单片草稿只能包含该素材本身这一集')


def effective_draft_photos(draft: Draft) -> list[DraftPhoto]:
    """相册保留全部有序图片；视频草稿只保留被图集或封面实际引用的 Telegram 图片。"""
    if draft.mode == 'album':
        return list(draft.photos)
    used: set[uuid.UUID] = {frame.photoId for frame in draft.frames
                            if frame.source == 'photo' and frame.photoId is not None}
    if draft.cover and draft.cover.photoId is not None:
        used.add(draft.cover.photoId)
    return [photo for photo in draft.photos if photo.id in used]


def to_rows(slot: str, draft: Draft) -> dict[str, Any]:
    cover = draft.cover
    kind = attachment = frame_id = None
    if cover:
        if cover.frameId:
            kind, frame_id = 'frame', cover.frameId
        else:
            kind, attachment = 'upload', attachment_id(cover.image) if cover.image else None
    return {
        'draft': {
            'id': draft.id,
            'slot': slot,
            'revision': draft.revision,
            'title': draft.title,
            'note': draft.note,
            'source_date': Date.fromisoformat(draft.date) if draft.date else None,
            'permission': draft.permission,
            'routes': draft.routes.model_dump(mode='json', exclude_none=True) if draft.routes is not None else None,
            'site_metadata': draft.metadata.model_dump(mode='json', exclude_none=True) if draft.metadata is not None else None,
            'bunny_person_id': draft.bunnyPersonId,
            'fixed_gallery_order': draft.fixedGalleryOrder,
            'cover_kind': kind,
            'cover_id': cover.id if cover else None,
            'cover_name': cover.name if cover else None,
            'cover_attachment_id': attachment,
            'cover_frame_id': frame_id,
            'cover_photo_id': cover.photoId if cover else None,
            'cover_synthesized': bool(cover.synthesized) if cover else False,
            'cover_index': draft.coverIndex,
            'published_at': datetime.fromisoformat(draft.publishedAt.replace('Z', '+00:00')) if draft.publishedAt else None,
            'force_noindex': draft.forceNoindex,
            'skip_watermark': bool(draft.skipWatermark),
            'merge_episodes': bool(draft.mergeEpisodes),
            'auto_cover': draft.autoCover.model_dump(mode='json', exclude_none=True) if draft.autoCover is not None else None,
        },
        'episodes': [
            {'id': e.id, 'draft_id': draft.id, 'asset_id': e.asset, 'title': e.title, 'position': i}
            for i, e in enumerate(draft.episodes)
        ],
        'frames': [
            {
                'id': f.id, 'draft_id': draft.id, 'episode_id': f.episode, 'asset_id': f.asset,
                'ms': f.ms, 'position': i, 'image_attachment_id': attachment_id(f.image) if f.image else None, 'origin_id': f.originId,
                'source_kind': f.source, 'file_name': f.name, 'photo_id': f.photoId,
            }
            for i, f in enumerate(draft.frames)
        ],
        'photos': [
            {'draft_id': draft.id, 'photo_id': p.id, 'asset_id': p.asset, 'position': i,
             'attachment_id': attachment_id(p.image) if p.image else None, 'file_name': p.name}
            for i, p in enumerate(draft.photos)
        ],
    }


def from_rows(draft: dict, episodes: list[dict], frames: list[dict], media_types: dict[uuid.UUID, str],
              photos: list[dict] | None = None) -> Draft:
    episodes = sorted(episodes, key=lambda r: r['position'])
    frames = sorted(frames, key=lambda r: r['position'])
    photos = sorted(photos or [], key=lambda r: r['position'])
    photo_docs = [
        {'id': p['photo_id'], 'asset': p['asset_id'],
         'image': attachment_url(p['attachment_id'], media_types[p['attachment_id']]) if p['attachment_id'] else '',
         **({'name': p['file_name']} if p.get('file_name') else {})}
        for p in photos
    ]
    photo_by_attachment = {(p['asset_id'], p['attachment_id']): p['photo_id'] for p in photos if p['attachment_id']}
    frame_docs = [
        {
            'id': f['id'], 'episode': f['episode_id'], 'asset': f['asset_id'], 'ms': f['ms'],
            'image': attachment_url(f['image_attachment_id'], media_types[f['image_attachment_id']]) if f['image_attachment_id'] else '',
            'originId': f.get('origin_id'),
            'source': f.get('source_kind', 'frame'), 'name': f.get('file_name'),
            **({'photoId': f.get('photo_id') or photo_by_attachment[f['asset_id'], f['image_attachment_id']]}
               if f.get('source_kind') == 'photo' else {}),
        }
        for f in frames
    ]
    cover = None
    if draft['cover_kind'] == 'frame':
        source = next(f for f in frame_docs if f['id'] == draft['cover_frame_id'])
        cover = {'name': draft['cover_name'], 'image': source['image'], 'frameId': draft['cover_frame_id']}
    elif draft['cover_kind'] == 'upload':
        att = draft['cover_attachment_id']
        cover = {'name': draft['cover_name'], 'image': attachment_url(att, media_types[att]) if att else ''}
    if cover is not None and draft['cover_id'] is not None:
        cover['id'] = draft['cover_id']
    if cover is not None and draft.get('cover_photo_id') is not None:
        cover['photoId'] = draft['cover_photo_id']
    if cover is not None and draft.get('cover_synthesized') is True:
        cover['synthesized'] = True
    doc: dict[str, Any] = {
        'id': draft['id'],
        'mode': 'album' if draft['slot'].startswith('album:') else 'single' if draft['slot'].startswith('single:') else 'collection',
        'title': draft['title'],
        'note': draft['note'],
        'date': draft['source_date'].isoformat() if draft['source_date'] else '',
        'permission': draft['permission'],
        'episodes': [{'id': e['id'], 'asset': e['asset_id'], 'title': e['title']} for e in episodes],
        'frames': frame_docs,
        'photos': photo_docs,
        'cover': cover,
    }
    for key, column in (('revision', 'revision'), ('routes', 'routes'), ('fixedGalleryOrder', 'fixed_gallery_order'),
                        ('metadata', 'site_metadata'), ('bunnyPersonId', 'bunny_person_id'),
                        ('coverIndex', 'cover_index'), ('autoCover', 'auto_cover')):
        if draft.get(column) is not None:
            doc[key] = draft[column]
    if draft.get('published_at') is not None:
        value = draft['published_at']
        doc['publishedAt'] = value.isoformat() if hasattr(value, 'isoformat') else value
    if draft.get('force_noindex') is not None:
        doc['forceNoindex'] = draft['force_noindex']
    if draft.get('skip_watermark') is True:
        doc['skipWatermark'] = True
    if draft.get('merge_episodes') is True:
        doc['mergeEpisodes'] = True
    if not photo_docs:
        doc.pop('photos', None)
    if not episodes:
        doc.pop('episodes', None)
    return Draft.model_validate(doc)
