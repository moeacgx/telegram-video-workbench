"""画册与视频截图水印设计配置存储与接口。"""
from __future__ import annotations

import base64
import binascii
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import store
from .attachments import AttachmentError, IntegrityError, sniff
from .drafts import attachment_url
from .publish_jobs.snapshot import FrozenWatermark

MAX_STAMP_BYTES = 512 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class WatermarkStyle(_Strict):
    kind: Literal['text', 'logo'] = 'text'
    text: str = Field(default='WWW.BIELAOZAI.TV', max_length=120)
    font: Literal['serif', 'heavy', 'italic', 'brush'] = 'serif'
    color: str = Field(default='#ffffff', pattern=r'^#[0-9a-fA-F]{6}$')
    stroke: bool = True
    mode: Literal['corner', 'banner', 'tile', 'dual'] = 'corner'
    anchor: Literal['tl', 'tc', 'tr', 'ml', 'mc', 'mr', 'bl', 'bc', 'br'] = 'br'
    size: int = Field(default=26, strict=True, ge=10, le=95)
    opacity: int = Field(default=55, strict=True, ge=5, le=100)
    angle: int = Field(default=0, strict=True, ge=-45, le=45)
    margin: int = Field(default=4, strict=True, ge=0, le=25)
    density: int = Field(default=3, strict=True, ge=2, le=5)


class WatermarkSceneConfig(WatermarkStyle):
    enabled: bool = False
    stampAttachmentId: UUID | None = None
    stampSha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    stampUrl: str | None = Field(default=None, max_length=200)


class WatermarkPreset(_Strict):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=40)
    config: WatermarkStyle


EpisodeCoverPolicy = Literal['collection', 'first_shot']


class WatermarkConfig(_Strict):
    album: WatermarkSceneConfig = Field(default_factory=lambda: WatermarkSceneConfig(
        enabled=False, mode='corner', anchor='br', size=26, opacity=55,
    ))
    shot: WatermarkSceneConfig = Field(default_factory=lambda: WatermarkSceneConfig(
        enabled=False, mode='banner', anchor='mc', size=72, opacity=36,
    ))
    singleCoverUsesShot: bool = True
    episodeCoverPolicy: EpisodeCoverPolicy = 'collection'
    presets: list[WatermarkPreset] = Field(default_factory=list, max_length=30)


class WatermarkUpdateRequest(_Strict):
    baseRevision: int = Field(strict=True, ge=1)
    config: WatermarkConfig
    albumStampPngBase64: str | None = None
    shotStampPngBase64: str | None = None


def default_watermark_config() -> WatermarkConfig:
    return WatermarkConfig()


def _parse_config(raw) -> WatermarkConfig:
    if not isinstance(raw, dict) or not raw:
        return default_watermark_config()
    try:
        return WatermarkConfig.model_validate(raw)
    except Exception:
        return default_watermark_config()


def _decode_stamp_png(encoded: str) -> bytes:
    body = encoded.strip()
    if body.startswith('data:image/png;base64,'):
        body = body.split(',', 1)[1]
    if len(body) > MAX_STAMP_BYTES * 2:
        raise HTTPException(422, '水印印章 PNG 体积超过 512 KB 限制。')
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, '水印印章 PNG 编码无效。') from None
    if not raw or len(raw) > MAX_STAMP_BYTES:
        raise HTTPException(422, '水印印章 PNG 体积须在 1 字节至 512 KB 之间。')
    if sniff(raw) != 'image/png':
        raise HTTPException(422, '水印印章必须为有效的 PNG 透明图片。')
    return raw


def _scene_to_frozen(scene: WatermarkSceneConfig) -> FrozenWatermark | None:
    if not scene.enabled or scene.stampAttachmentId is None or not scene.stampSha256:
        return None
    return FrozenWatermark(
        stamp_attachment_id=scene.stampAttachmentId,
        stamp_sha256=scene.stampSha256,
        mode=scene.mode,
        anchor=scene.anchor,
        size=scene.size,
        opacity=scene.opacity,
        angle=scene.angle,
        margin=scene.margin,
        density=scene.density,
    )


def load_publish_image_policies(
    conn,
) -> tuple[FrozenWatermark | None, FrozenWatermark | None, bool, EpisodeCoverPolicy]:
    """读取当前已启用的画册/视频截图水印冻结配置及合集分集封面策略。"""
    row = conn.execute('SELECT config FROM watermark_settings WHERE singleton').fetchone()
    if not row:
        return None, None, True, 'collection'
    cfg = _parse_config(row['config'])
    return _scene_to_frozen(cfg.album), _scene_to_frozen(cfg.shot), bool(cfg.singleCoverUsesShot), cfg.episodeCoverPolicy


def load_frozen_watermarks(conn) -> tuple[FrozenWatermark | None, FrozenWatermark | None, bool]:
    """读取当前已启用的画册/视频截图水印冻结配置。"""
    album_wm, shot_wm, single_cover_wm, _ = load_publish_image_policies(conn)
    return album_wm, shot_wm, single_cover_wm


def watermark_router(db, files, authorize) -> APIRouter:
    router = APIRouter(prefix='/api/watermark', dependencies=[Depends(authorize)])

    @router.get('/settings')
    def read_settings():
        with db() as conn:
            row = conn.execute('SELECT revision, config FROM watermark_settings WHERE singleton').fetchone()
            if not row:
                return {'revision': 1, 'config': default_watermark_config().model_dump(mode='json')}
            cfg = _parse_config(row['config'])
            return {'revision': row['revision'], 'config': cfg.model_dump(mode='json')}

    @router.put('/settings')
    def save_settings(body: WatermarkUpdateRequest):
        def bind_stamp(conn, scene: WatermarkSceneConfig, stamp_b64: str | None) -> WatermarkSceneConfig:
            if stamp_b64:
                raw = _decode_stamp_png(stamp_b64)
                try:
                    stored = files.check(raw, 'image/png', None)
                    files.write(stored, raw)
                except (AttachmentError, IntegrityError) as exc:
                    raise HTTPException(422, str(exc)) from None
                att = store.put_attachment(conn, stored)
                return scene.model_copy(update={
                    'stampAttachmentId': att['id'],
                    'stampSha256': att['sha256'],
                    'stampUrl': attachment_url(att['id'], att['media_type']),
                })
            if scene.stampAttachmentId is not None:
                att = store.get_attachment(conn, scene.stampAttachmentId)
                if not att or att['media_type'] != 'image/png' or (scene.stampSha256 and att['sha256'] != scene.stampSha256):
                    raise HTTPException(422, '引用的水印印章附件不存在或校验不一致，请重新保存。')
                return scene.model_copy(update={
                    'stampSha256': att['sha256'],
                    'stampUrl': attachment_url(att['id'], att['media_type']),
                })
            if scene.enabled:
                raise HTTPException(422, '启用水印前缺少透明印章 PNG，请刷新页面后重试。')
            return scene

        with db() as conn, conn.transaction():
            album = bind_stamp(conn, body.config.album, body.albumStampPngBase64)
            shot = bind_stamp(conn, body.config.shot, body.shotStampPngBase64)
            next_cfg = body.config.model_copy(update={'album': album, 'shot': shot})
            row = conn.execute(
                'UPDATE watermark_settings SET revision = revision + 1, config = %s, updated_at = now() '
                'WHERE singleton AND revision = %s RETURNING revision',
                (Jsonb(next_cfg.model_dump(mode='json')), body.baseRevision),
            ).fetchone()
            if not row:
                raise HTTPException(409, '水印配置已被其他会话更新，请刷新后重试。')
            return {'revision': row['revision'], 'config': next_cfg.model_dump(mode='json')}

    return router
