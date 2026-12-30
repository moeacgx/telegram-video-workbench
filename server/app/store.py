"""PostgreSQL data access. Every write is one transaction guarded by an optimistic version check."""
from __future__ import annotations

import uuid
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from .attachments import Stored
from .drafts import (
    Draft, FrameOrigin, PhotoOrigin, attachment_id, attachment_url, check_slot, effective_draft_photos,
    from_rows, to_rows,
)


class Conflict(Exception):
    def __init__(self, current: int | None):
        super().__init__('draft version changed')
        self.current = current


def schema_version(conn: psycopg.Connection) -> str | None:
    if conn.execute("SELECT to_regclass('schema_migrations') AS t").fetchone()['t'] is None:
        return None
    return conn.execute('SELECT max(version) AS v FROM schema_migrations').fetchone()['v']


def put_attachment(conn: psycopg.Connection, stored: Stored) -> dict:
    return conn.execute(
        'INSERT INTO attachments (id, sha256, size_bytes, media_type, storage_key) VALUES (%s, %s, %s, %s, %s) '
        'ON CONFLICT (sha256) DO UPDATE SET sha256 = EXCLUDED.sha256 '
        'RETURNING id, sha256, size_bytes, media_type, storage_key',
        (uuid.uuid4(), stored.sha256, stored.size, stored.media_type, stored.key),
    ).fetchone()


def get_attachment(conn: psycopg.Connection, att_id: uuid.UUID) -> dict | None:
    return conn.execute(
        'SELECT id, sha256, size_bytes, media_type, storage_key FROM attachments WHERE id = %s', (att_id,)
    ).fetchone()


def put_frame_origin(conn, *, asset_id, original_sha256, original_size, ms, attachment) -> FrameOrigin:
    values = (uuid.uuid4(), asset_id, f'intake:{asset_id}', original_sha256, original_size, ms,
              attachment['id'], attachment['sha256'])
    row = conn.execute(
        'INSERT INTO frame_origins (id, asset_id, original_version, original_sha256, original_size, ms, '
        'attachment_id, image_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) '
        'ON CONFLICT (asset_id, original_sha256, ms, attachment_id) DO NOTHING RETURNING *', values).fetchone()
    if row is None:
        row = conn.execute('SELECT * FROM frame_origins WHERE asset_id = %s AND original_sha256 = %s '
                           'AND ms = %s AND attachment_id = %s', (asset_id, original_sha256, ms, attachment['id'])).fetchone()
    return FrameOrigin.model_validate(row)


def frame_origins(conn, draft: Draft) -> dict[uuid.UUID, FrameOrigin]:
    ids = {frame.originId for frame in draft.frames if frame.originId is not None}
    if not ids:
        return {}
    rows = conn.execute('SELECT f.* FROM frame_origins f JOIN attachments a ON a.id = f.attachment_id '
                        'WHERE f.id = ANY(%s) AND f.image_sha256 = a.sha256 AND a.media_type = %s',
                        (list(ids), 'image/jpeg')).fetchall()
    origins = {row['id']: FrameOrigin.model_validate(row) for row in rows}
    for frame in draft.frames:
        if frame.originId is not None and (frame.originId not in origins or not origins[frame.originId].matches(frame)):
            raise ValueError(f'截图 {frame.id} 的附件、素材或时间与服务端截帧记录不符。')
    return origins


def photo_origins(conn, draft: Draft, *, allow_pending: bool = False) -> dict[uuid.UUID, PhotoOrigin]:
    """Each referenced Telegram photo must be backed by its verified original attachment,
    or (when allow_pending=True) refer to a live registered photo asset awaiting background fetch."""
    if not draft.photos:
        return {}
    origins: dict[uuid.UUID, PhotoOrigin] = {}
    for photo in draft.photos:
        try:
            asset_id = uuid.UUID(photo.asset)
        except ValueError:
            raise ValueError('相册图片须绑定已登记的图片素材。') from None
        if not photo.image:
            if not allow_pending:
                raise ValueError('图片须先通过 Telegram 原图接口拉取并登记为附件。')
            live = conn.execute('''SELECT 1 FROM intake_assets
                WHERE id = %s AND trashed_at IS NULL AND media_kind = 'photo' AND NOT retired''',
                (asset_id,)).fetchone()
            if live is None:
                raise ValueError('图片素材不存在、已移除或不是已登记的图片素材。')
            continue
        att_id = attachment_id(photo.image)
        row = conn.execute('''SELECT p.* FROM photo_origins p
            JOIN attachments a ON a.id = p.attachment_id
            JOIN intake_assets ia ON ia.id = p.asset_id
            WHERE p.asset_id = %s AND p.attachment_id = %s AND a.sha256 = p.original_sha256
              AND a.size_bytes = p.original_size AND ia.trashed_at IS NULL
              AND ia.media_kind = 'photo' AND NOT ia.retired''', (asset_id, att_id)).fetchone()
        if row is None:
            raise ValueError('图片须先通过 Telegram 原图接口拉取并登记为附件。')
        origins[photo.id] = PhotoOrigin.model_validate(row)
    return origins


def lock_media_retention(conn, asset_id: str, *, wait: bool) -> bool:
    key = f'wvb-media-retention:{asset_id}'
    if wait:
        conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (key,))
        return True
    return conn.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS locked', (key,)).fetchone()['locked']


def has_unfinished_media_use(conn, asset_id: uuid.UUID) -> bool:
    return conn.execute('''SELECT EXISTS (
        SELECT 1 FROM telegram_original_jobs WHERE asset_id = %s AND state IN ('queued', 'claimed')
        UNION ALL
        SELECT 1 FROM publish_preparations p JOIN episodes e ON e.draft_id=p.work_id
        WHERE p.state='active' AND e.asset_id=%s
        UNION ALL
        SELECT 1 FROM publish_preparations p JOIN draft_photos dp ON dp.draft_id=p.work_id
        WHERE p.state='active' AND lower(replace(dp.asset_id,'-',''))=%s
        UNION ALL
        SELECT 1 FROM publish_original_pins AS p
        WHERE (p.original_ref = %s OR p.asset_id = %s) AND NOT EXISTS (
          SELECT 1 FROM publish_steps AS s
          WHERE (s.site, s.work_id, s.version) = (p.site, p.work_id, p.version)
            AND s.kind = 'publish' AND s.status = 'succeeded'
        )) AS pending''', (asset_id, str(asset_id), asset_id.hex, str(asset_id), str(asset_id))).fetchone()['pending']


# 版本提交后由发布队列负责重试和查看。原始资料仍供后台截帧、恢复和编辑下一版使用。
PENDING_DRAFT_CONDITION = '''
    NOT EXISTS (SELECT 1 FROM publish_preparations p WHERE p.work_id=d.id AND p.version=d.version)
      AND NOT EXISTS (SELECT 1 FROM publish_jobs j WHERE j.work_id=d.id AND j.version=d.version)
'''

PENDING_DRAFTS = ' FROM drafts d WHERE ' + PENDING_DRAFT_CONDITION

# 已核验的站点草稿会保留一个可选的公开步骤。获得公开授权后才计入待办。
PENDING_PUBLISH_STEP = """
    s.status IN ('pending','running','retry') AND NOT (
        s.kind='publish' AND s.status='pending' AND s.attempts=0
        AND EXISTS (SELECT 1 FROM publish_steps ready
                    WHERE (ready.site,ready.work_id,ready.version)=(s.site,s.work_id,s.version)
                      AND ready.kind='site_ready' AND ready.status='succeeded')
        AND NOT EXISTS (SELECT 1 FROM publish_approvals a
                        WHERE (a.site,a.work_id,a.version)=(s.site,s.work_id,s.version))
    )
"""

# A failed preparation stays in history, but cannot be retried after a source is removed.
DRAFT_HAS_REMOVED_ASSET = """(EXISTS (
    SELECT 1 FROM episodes e JOIN intake_assets a
      ON lower(replace(e.asset_id, '-', '')) = replace(a.id::text, '-', '')
    WHERE e.draft_id = d.id AND a.trashed_at IS NOT NULL
) OR EXISTS (
    SELECT 1 FROM draft_photos dp JOIN intake_assets a
      ON lower(replace(dp.asset_id, '-', '')) = replace(a.id::text, '-', '')
    WHERE dp.draft_id = d.id AND a.trashed_at IS NOT NULL
))"""
CURRENT_PREPARATIONS = """
    FROM publish_preparations p JOIN drafts d ON (p.work_id,p.version)=(d.id,d.version)
    WHERE (p.state='active' OR (p.state='failed' AND NOT """ + DRAFT_HAS_REMOVED_ASSET + ')) '


def list_drafts(conn: psycopg.Connection) -> list[dict]:
    return conn.execute('SELECT d.slot, d.version, d.id, d.title, d.updated_at ' + PENDING_DRAFTS + ' ORDER BY d.updated_at DESC').fetchall()


def mark_assets_submitted(conn, work_id):
    conn.execute('''UPDATE intake_assets a SET submitted_at=COALESCE(submitted_at,clock_timestamp())
                    WHERE EXISTS (SELECT 1 FROM episodes e WHERE e.draft_id=%s
                      AND lower(replace(e.asset_id,'-',''))=replace(a.id::text,'-',''))
                    OR EXISTS (SELECT 1 FROM draft_photos p WHERE p.draft_id=%s
                      AND lower(replace(p.asset_id,'-',''))=replace(a.id::text,'-',''))''', (work_id, work_id))


def load_draft(conn: psycopg.Connection, slot: str) -> tuple[int, datetime, Draft] | None:
    draft = conn.execute('SELECT * FROM drafts WHERE slot = %s', (slot,)).fetchone()
    if draft is None:
        return None
    episodes = conn.execute('SELECT * FROM episodes WHERE draft_id = %s ORDER BY position', (draft['id'],)).fetchall()
    frames = conn.execute('SELECT * FROM frames WHERE draft_id = %s ORDER BY position', (draft['id'],)).fetchall()
    photos = conn.execute('SELECT * FROM draft_photos WHERE draft_id = %s ORDER BY position', (draft['id'],)).fetchall()
    ids = [f['image_attachment_id'] for f in frames if f['image_attachment_id']]
    ids.extend(p['attachment_id'] for p in photos if p['attachment_id'])
    if draft['cover_attachment_id']:
        ids.append(draft['cover_attachment_id'])
    types = {}
    if ids:
        types = {r['id']: r['media_type'] for r in conn.execute('SELECT id, media_type FROM attachments WHERE id = ANY(%s)', (ids,))}
    return draft['version'], draft['updated_at'], from_rows(draft, episodes, frames, types, photos)


_COLUMNS = ('revision', 'title', 'note', 'source_date', 'permission', 'routes', 'site_metadata', 'bunny_person_id', 'fixed_gallery_order',
            'cover_kind', 'cover_id', 'cover_name', 'cover_attachment_id', 'cover_frame_id',
            'cover_photo_id', 'cover_synthesized', 'cover_index', 'published_at', 'force_noindex', 'skip_watermark', 'merge_episodes', 'auto_cover')


def save_draft(conn: psycopg.Connection, slot: str, draft: Draft, base_version: int | None, *,
               require_frame_origins: bool = False) -> tuple[int, datetime, Draft]:
    check_slot(slot, draft)
    stored_draft = draft.model_copy(update={'photos': effective_draft_photos(draft)})
    rows = to_rows(slot, stored_draft)
    params = dict(rows['draft'])
    for column in ('routes', 'site_metadata', 'auto_cover'):
        if params[column] is not None:
            params[column] = Jsonb(params[column])
    with conn.transaction():
        current_row = conn.execute('SELECT id, version FROM drafts WHERE slot = %s FOR UPDATE', (slot,)).fetchone()
        current = current_row['version'] if current_row else None
        # A lost save response can be retried only for the exact next version and contents.
        if current == (base_version or 0) + 1 and current_row['id'] == draft.id:
            saved = load_draft(conn, slot)
            if saved and saved[2] == stored_draft:
                return saved
        if base_version != current or current_row and current_row['id'] != draft.id:
            raise Conflict(current)
        if current_row and conn.execute("SELECT 1 FROM publish_preparations WHERE work_id=%s AND version=%s AND state='active'",
                                        (draft.id, current)).fetchone():
            raise ValueError('本版正在获取原片或截帧，请等待后台处理完成后再保存。')
        # Same lock as cleanup and publish confirmation; check only after acquiring it.
        asset_ids = set()
        for episode in draft.episodes:
            try:
                asset_ids.add(uuid.UUID(episode.asset))
            except ValueError:
                continue  # legacy/prototype draft references are not registered assets
        for photo in stored_draft.photos:
            try:
                asset_ids.add(uuid.UUID(photo.asset))
            except ValueError:
                raise ValueError('图片须绑定已登记的图片素材。') from None
        for asset_id in sorted(asset_ids):
            lock_media_retention(conn, str(asset_id), wait=True)
            if conn.execute('SELECT 1 FROM intake_assets WHERE id = %s AND trashed_at IS NOT NULL',
                            (asset_id,)).fetchone():
                raise ValueError('素材已移除，请从草稿中移除该引用。')
        frame_origins(conn, draft)
        photos = photo_origins(conn, stored_draft, allow_pending=True)
        pending_photos = {p.id: p for p in stored_draft.photos if not p.image}
        if require_frame_origins:
            if draft.cover and not draft.cover.frameId:
                if not draft.cover.image:
                    if not (draft.cover.photoId and draft.cover.photoId in pending_photos):
                        raise ValueError('海报须来自已授权的图片上传接口，或绑定待拉取的 Telegram 图片。')
                else:
                    att_id = attachment_id(draft.cover.image)
                    row = conn.execute('SELECT a.*,EXISTS(SELECT 1 FROM editor_image_uploads u WHERE u.attachment_id=a.id) AS uploaded '
                                       'FROM attachments a WHERE a.id=%s', (att_id,)).fetchone()
                    legacy_cover = conn.execute("SELECT 1 FROM drafts WHERE id=%s AND cover_kind='upload' AND cover_attachment_id=%s",
                                               (draft.id, att_id)).fetchone() if current_row else None
                    photo_covered = bool(draft.cover.photoId and draft.cover.photoId in photos
                                         and photos[draft.cover.photoId].attachment_id == att_id)
                    if not row or attachment_url(att_id, row['media_type']) != draft.cover.image or not (row['uploaded'] or legacy_cover or photo_covered):
                        raise ValueError('海报须来自已授权的图片上传接口，旧海报可原样保留。')
            if draft.autoCover:
                for layer_url in (draft.autoCover.overlayUrl, draft.autoCover.underHeroWatermarkUrl):
                    if not layer_url:
                        continue
                    att_id = attachment_id(layer_url)
                    row = conn.execute('SELECT a.* FROM attachments a JOIN editor_image_uploads u ON u.attachment_id=a.id WHERE a.id=%s', (att_id,)).fetchone()
                    if not row or attachment_url(att_id, row['media_type']) != layer_url:
                        raise ValueError('自动封面叠加层须来自已授权的图片上传接口。')
            uploads = [frame for frame in draft.frames if frame.source == 'upload']
            for frame in draft.frames:
                if frame.source != 'photo':
                    continue
                if not frame.image:
                    pending_photo = pending_photos.get(frame.photoId)
                    if pending_photo is None or pending_photo.asset != frame.asset:
                        raise ValueError('Telegram 图片须与本草稿登记的图片一致。')
                    continue
                origin = photos.get(frame.photoId)
                att_id = attachment_id(frame.image)
                if origin is None or origin.attachment_id != att_id or str(origin.asset_id) != frame.asset:
                    raise ValueError('Telegram 图片须与已登记的图片原图附件一致。')
            for frame in uploads:
                try:
                    asset_id = uuid.UUID(frame.asset)
                except ValueError:
                    raise ValueError('手传图片须绑定已登记的服务端素材。') from None
                if not conn.execute("SELECT 1 FROM intake_assets WHERE id=%s AND trashed_at IS NULL AND media_kind='video'", (asset_id,)).fetchone():
                    raise ValueError('手传图片所属素材不存在或已移除。')
                att_id = attachment_id(frame.image)
                row = conn.execute('SELECT a.* FROM attachments a JOIN editor_image_uploads u ON u.attachment_id=a.id WHERE a.id=%s', (att_id,)).fetchone()
                if not row or attachment_url(att_id, row['media_type']) != frame.image:
                    raise ValueError('手传图片必须来自已授权的图片上传接口。')
            unverified = [frame for frame in rows['frames'] if frame['source_kind'] == 'frame' and frame['image_attachment_id'] and frame['origin_id'] is None]
            legacy = {}
            if unverified and current_row and current_row['id'] == draft.id:
                previous = conn.execute('SELECT id, asset_id, ms, image_attachment_id FROM frames '
                                        "WHERE draft_id = %s AND origin_id IS NULL AND source_kind='frame'", (draft.id,)).fetchall()
                legacy = {row['id']: row for row in previous}
            for frame in unverified:
                if legacy.get(frame['id']) != {key: frame[key] for key in ('id', 'asset_id', 'ms', 'image_attachment_id')}:
                    raise ValueError('新增或修改的截图需要从原片重新截取并记录出处。')
        params['version'] = (current or 0) + 1
        if current_row:
            assignments = ', '.join(f'{c} = %({c})s' for c in _COLUMNS)
            conn.execute(f'UPDATE drafts SET version = %(version)s, {assignments}, updated_at = now() WHERE id = %(id)s', params)
            conn.execute('DELETE FROM episodes WHERE draft_id = %s', (draft.id,))  # frames cascade
            conn.execute('DELETE FROM draft_photos WHERE draft_id = %s', (draft.id,))
        else:
            columns = ('id', 'slot', 'version', *_COLUMNS)
            conn.execute(
                f'INSERT INTO drafts ({", ".join(columns)}) VALUES ({", ".join(f"%({c})s" for c in columns)})', params
            )
        with conn.cursor() as cur:
            if rows['episodes']:
                cur.executemany(
                    'INSERT INTO episodes (id, draft_id, asset_id, title, position) '
                    'VALUES (%(id)s, %(draft_id)s, %(asset_id)s, %(title)s, %(position)s)', rows['episodes'])
            if rows['frames']:
                cur.executemany(
                    'INSERT INTO frames (id, draft_id, episode_id, asset_id, ms, position, image_attachment_id, origin_id, source_kind, file_name, photo_id) '
                    'VALUES (%(id)s, %(draft_id)s, %(episode_id)s, %(asset_id)s, %(ms)s, %(position)s, %(image_attachment_id)s, %(origin_id)s, %(source_kind)s, %(file_name)s, %(photo_id)s)',
                    rows['frames'])
            if rows['photos']:
                cur.executemany(
                    'INSERT INTO draft_photos (draft_id, photo_id, asset_id, position, attachment_id, file_name) '
                    'VALUES (%(draft_id)s, %(photo_id)s, %(asset_id)s, %(position)s, %(attachment_id)s, %(file_name)s)',
                    rows['photos'])
        saved = load_draft(conn, slot)
    assert saved is not None
    return saved


def delete_all(conn: psycopg.Connection) -> int:
    """Clear drafts (the prototype's 重新试用). Attachments stay: they are immutable and may be shared."""
    with conn.transaction():
        return conn.execute('DELETE FROM drafts').rowcount
