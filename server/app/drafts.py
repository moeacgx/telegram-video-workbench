"""Draft document shape (mirrors src/model.ts Draft) and its mapping to / from table rows.

The mapping is pure so the round trip can be tested without a database.
"""
from __future__ import annotations

import re
import uuid
from datetime import date as Date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .site_metadata import SiteId, SiteMetadata

# 草稿通过 JSON 交给浏览器，毫秒值须可由 JavaScript 整数精确往返。
MAX_FRAME_MS = 2**53 - 1
ASSET = r'^[A-Za-z0-9_-]{1,64}$'
SLOT = re.compile(r'^(collection(?::[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})?|single:([A-Za-z0-9_-]{1,64}))$')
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
    source: Literal['frame', 'upload'] = 'frame'
    name: str | None = Field(default=None, max_length=300)

    @model_validator(mode='after')
    def _source(self):
        if self.source == 'upload':
            if not self.image or self.ms is not None or self.originId is not None:
                raise ValueError('手传图片必须引用独立附件，不得包含时间点或截帧出处。')
        elif self.ms is None or self.name is not None:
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


class Cover(_Strict):
    name: str = Field(max_length=300)
    image: str
    id: uuid.UUID | None = None
    frameId: uuid.UUID | None = None


class DraftSiteMetadata(SiteMetadata):
    # 与站点 Decimal(12, 2) 同精度，沿用草稿已有的 JSON 字段保存。
    price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)


class Draft(_Strict):
    id: uuid.UUID
    mode: Literal['single', 'collection'] | None = None
    revision: str | None = Field(default=None, max_length=100)
    routes: Routes | None = None
    metadata: DraftSiteMetadata | None = None
    bunnyPersonId: SiteId | None = None
    title: str = Field(max_length=300)
    note: str = Field(default='', max_length=5000)
    date: str = Field(default='', pattern=r'^(\d{4}-\d{2}-\d{2})?$')
    permission: Literal['公开', '会员', '付费']
    episodes: list[Episode] = Field(min_length=1, max_length=50)
    frames: list[Frame] = Field(default_factory=list, max_length=200)
    fixedGalleryOrder: bool | None = None
    cover: Cover | None = None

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
        episodes = {e.id: e for e in self.episodes}
        if len(episodes) != len(self.episodes):
            raise ValueError('分集 ID 重复')
        if len({f.id for f in self.frames}) != len(self.frames):
            raise ValueError('截图 ID 重复')
        for frame in self.frames:
            episode = episodes.get(frame.episode)
            if episode is None:
                raise ValueError(f'截图 {frame.id} 指向不存在的分集')
            if episode.asset != frame.asset:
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
                attachment_id(self.cover.image)
        return self

    def doc(self) -> dict[str, Any]:
        doc = self.model_dump(mode='json', exclude_none=True)
        for frame in doc['frames']:
            if frame.get('source') == 'upload':
                frame['ms'] = None
        return doc


def check_slot(slot: str, draft: Draft) -> None:
    match = SLOT.match(slot)
    if not match:
        raise ValueError('草稿槽位须为 collection、collection:<作品ID> 或 single:<素材ID>')
    mode = 'single' if slot.startswith('single:') else 'collection'
    if draft.mode is not None and draft.mode != mode:
        raise ValueError('作品模式与草稿槽位不一致。')
    draft.mode = mode
    if slot.startswith('collection:') and slot != f'collection:{draft.id}':
        raise ValueError('合集地址与作品 ID 不符。')
    asset = match.group(2)
    if asset and (len(draft.episodes) != 1 or draft.episodes[0].asset != asset):
        raise ValueError('单片草稿只能包含该素材本身这一集')


def to_rows(slot: str, draft: Draft) -> dict[str, Any]:
    cover = draft.cover
    kind = attachment = frame_id = None
    if cover:
        if cover.frameId:
            kind, frame_id = 'frame', cover.frameId
        else:
            kind, attachment = 'upload', attachment_id(cover.image)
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
        },
        'episodes': [
            {'id': e.id, 'draft_id': draft.id, 'asset_id': e.asset, 'title': e.title, 'position': i}
            for i, e in enumerate(draft.episodes)
        ],
        'frames': [
            {
                'id': f.id, 'draft_id': draft.id, 'episode_id': f.episode, 'asset_id': f.asset,
                'ms': f.ms, 'position': i, 'image_attachment_id': attachment_id(f.image) if f.image else None, 'origin_id': f.originId,
                'source_kind': f.source, 'file_name': f.name,
            }
            for i, f in enumerate(draft.frames)
        ],
    }


def from_rows(draft: dict, episodes: list[dict], frames: list[dict], media_types: dict[uuid.UUID, str]) -> Draft:
    episodes = sorted(episodes, key=lambda r: r['position'])
    frames = sorted(frames, key=lambda r: r['position'])
    frame_docs = [
        {
            'id': f['id'], 'episode': f['episode_id'], 'asset': f['asset_id'], 'ms': f['ms'],
            'image': attachment_url(f['image_attachment_id'], media_types[f['image_attachment_id']]) if f['image_attachment_id'] else '',
            'originId': f.get('origin_id'),
            'source': f.get('source_kind', 'frame'), 'name': f.get('file_name'),
        }
        for f in frames
    ]
    cover = None
    if draft['cover_kind'] == 'frame':
        source = next(f for f in frame_docs if f['id'] == draft['cover_frame_id'])
        cover = {'name': draft['cover_name'], 'image': source['image'], 'frameId': draft['cover_frame_id']}
    elif draft['cover_kind'] == 'upload':
        att = draft['cover_attachment_id']
        cover = {'name': draft['cover_name'], 'image': attachment_url(att, media_types[att])}
    if cover is not None and draft['cover_id'] is not None:
        cover['id'] = draft['cover_id']
    doc: dict[str, Any] = {
        'id': draft['id'],
        'mode': 'single' if draft['slot'].startswith('single:') else 'collection',
        'title': draft['title'],
        'note': draft['note'],
        'date': draft['source_date'].isoformat() if draft['source_date'] else '',
        'permission': draft['permission'],
        'episodes': [{'id': e['id'], 'asset': e['asset_id'], 'title': e['title']} for e in episodes],
        'frames': frame_docs,
        'cover': cover,
    }
    for key, column in (('revision', 'revision'), ('routes', 'routes'), ('fixedGalleryOrder', 'fixed_gallery_order'),
                        ('metadata', 'site_metadata'), ('bunnyPersonId', 'bunny_person_id')):
        if draft.get(column) is not None:
            doc[key] = draft[column]
    return Draft.model_validate(doc)
