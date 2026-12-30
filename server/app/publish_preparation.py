"""Durable local preparation. Remote writes belong exclusively to the publication queue."""
import asyncio
import logging
import subprocess
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from fastapi import HTTPException

from . import store, telegram_application
from .assets_api import CacheDirLocator
from .cover_synth import MAX_COVER_SHOTS, MAX_DIAGONAL_SHOTS, synthesize_cover_webp
from .drafts import attachment_id
from .frames import NoFrameError, frame_jpeg
from .intake import PgIntakeStore
from .library_cleanup import reader
from .media_preview.original import OriginalDamaged, OriginalUnverified, PreviewFailed
from .telegram.jobs import PgOriginalJobs
from .telegram.originals import CacheRejected, ProtectedOriginal, original_target, relay_channel
from .telegram.photos import PhotoRejected, PhotoUnavailable, fetch_photo_original
from .telegram.runtime import AccountBusy, SourceDenied
from .video_merge import VideoMergeError, create_merged_asset


class Preparation:
    def __init__(self, db, media, sources, source_store, active, load_settings, record_frame, files=None):
        self.db, self.media, self.sources = db, media, sources
        self.source_store, self.active, self.load_settings = source_store, active, load_settings
        self.record_frame = record_frame
        self.files = files
        self.stop = asyncio.Event()

    async def start(self):
        self.stop.clear()
        self.task = asyncio.create_task(self.run())

    async def shutdown(self):
        self.stop.set()
        await self.task

    async def run(self):
        while not self.stop.is_set():
            try:
                if await asyncio.to_thread(self.tick):
                    continue
            except Exception as exc:
                logging.getLogger(__name__).warning('Preparation queue unavailable: %s', type(exc).__name__)
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    def tick(self):
        # Session lock dies with the connection. No transaction spans download or FFmpeg.
        with self.db() as conn:
            rows = conn.execute("""SELECT work_id,version FROM publish_preparations
                                   WHERE state='active' AND due<=now() ORDER BY due LIMIT 16""")
            for candidate in rows.fetchall():
                key = candidate['work_id'], candidate['version']
                if not conn.execute('SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS ok',
                                    (f'wvb-prepare:{key[0]}',)).fetchone()['ok']:
                    continue
                row = conn.execute("""SELECT p.*,d.slot FROM publish_preparations p JOIN drafts d
                                      ON (d.id,d.version)=(p.work_id,p.version)
                                      WHERE p.work_id=%s AND p.version=%s AND p.state='active' AND due<=now()""", key).fetchone()
                if not row:
                    continue
                try:
                    self.process(conn, row, key)
                except Exception as exc:
                    if isinstance(exc, HTTPException):
                        reason = str(exc.detail)
                    elif isinstance(exc, (VideoMergeError, CacheRejected, SourceDenied, PreviewFailed, NoFrameError)):
                        reason = str(exc)
                    elif isinstance(exc, LookupError):
                        reason = '素材或原片记录不存在，请核对素材库。'
                    elif isinstance(exc, (ValueError, subprocess.SubprocessError, OSError)):
                        reason = '无法读取或解码原片，请检查缓存、时间点和 FFmpeg。'
                    else:
                        reason = '后台处理暂时不可用，请重试。'
                    conn.execute("""UPDATE publish_preparations SET state='failed',error=%s
                                    WHERE work_id=%s AND version=%s AND state='active'""", (reason[:600], *key))
                return True
        return False

    def _bind_photo_attachment(self, conn, draft_id: UUID, photo_id: UUID, att_id: UUID) -> None:
        conn.execute('''UPDATE draft_photos SET attachment_id = %s
                        WHERE draft_id = %s AND photo_id = %s AND attachment_id IS NULL''',
                     (att_id, draft_id, photo_id))
        conn.execute('''UPDATE frames SET image_attachment_id = %s
                        WHERE draft_id = %s AND source_kind = 'photo' AND photo_id = %s AND image_attachment_id IS NULL''',
                     (att_id, draft_id, photo_id))
        conn.execute('''UPDATE drafts SET cover_attachment_id = %s
                        WHERE id = %s AND cover_kind = 'upload' AND cover_photo_id = %s AND cover_attachment_id IS NULL''',
                     (att_id, draft_id, photo_id))

    def _prepare_photos(self, conn, draft, key, stage) -> bool:
        pending = [photo for photo in draft.photos if not photo.image]
        if not pending:
            return True
        remaining = []
        for photo in pending:
            try:
                asset = UUID(photo.asset)
            except ValueError:
                raise HTTPException(422, '图片未绑定有效的服务端素材。') from None
            existing = conn.execute('''SELECT p.attachment_id FROM photo_origins p
                JOIN attachments a ON a.id = p.attachment_id
                JOIN intake_assets ia ON ia.id = p.asset_id
                WHERE p.asset_id = %s AND a.sha256 = p.original_sha256
                  AND a.size_bytes = p.original_size AND ia.trashed_at IS NULL
                  AND ia.media_kind = 'photo' AND NOT ia.retired
                ORDER BY p.created_at DESC LIMIT 1''', (asset,)).fetchone()
            if existing:
                self._bind_photo_attachment(conn, draft.id, photo.id, existing['attachment_id'])
            else:
                remaining.append((photo, asset))
        if not remaining:
            return True
        if self.files is None:
            raise HTTPException(503, '附件存储未配置，无法后台拉取图片原图。')
        app = telegram_application.load(self.db)
        if not app.enabled or not app.relay:
            raise HTTPException(503, '请先启用 Telegram 并配置中转频道，用于拉取图片原图。')
        self.sources.refresh(self.source_store.all())
        total = len(remaining)
        for index, (photo, asset) in enumerate(remaining, 1):
            if self.stop.is_set():
                return False
            stage(f'拉取图片原图 {index}/{total}')
            with reader(self.db, asset):
                tg_token = telegram_application.current.set(app)
                try:
                    fetched = asyncio.run(fetch_photo_original(self.db, self.sources, asset, self.files))
                except AccountBusy:
                    conn.execute(
                        "UPDATE publish_preparations SET stage=%s, due=now()+interval '3 seconds' WHERE work_id=%s AND version=%s",
                        (f'等待 Telegram 账号空闲（图片 {index}/{total}）', *key))
                    return False
                except (PhotoRejected, ProtectedOriginal, PhotoUnavailable, LookupError, SourceDenied, CacheRejected) as exc:
                    raise HTTPException(409, str(exc)) from None
                finally:
                    telegram_application.current.reset(tg_token)
            self._bind_photo_attachment(conn, draft.id, photo.id, UUID(fetched['attachmentId']))
        return True

    def _synthesize_auto_cover(self, conn, slot: str, stage) -> None:
        loaded = store.load_draft(conn, slot)
        if loaded is None:
            return
        _, _, draft = loaded
        plan = draft.autoCover
        if plan is None or draft.compose_cover:
            return
        if self.files is None:
            raise HTTPException(503, '附件存储未配置，无法后台自动合成封面。')
        stage('后台自动合成封面')
        frames_with_img = [f for f in draft.frames if f.image]
        if not frames_with_img:
            raise HTTPException(422, '后台截帧后未找到可用于合成封面的截图。')
        # Put the frame marked as cover first (C-position hero), followed by the remaining frames in gallery order.
        if draft.cover and draft.cover.frameId:
            hero = next((f for f in frames_with_img if f.id == draft.cover.frameId), None)
            if hero is not None:
                frames_with_img = [hero, *[f for f in frames_with_img if f.id != hero.id]]

        def read_att(url: str) -> bytes:
            att = store.get_attachment(conn, attachment_id(url))
            if att is None:
                raise HTTPException(409, '自动合成封面所需附件不存在。')
            return self.files.verify(att['storage_key'], att['sha256']).read_bytes()

        limit = MAX_DIAGONAL_SHOTS if plan.layout == 'diagonal' else MAX_COVER_SHOTS
        shot_bytes = [read_att(f.image) for f in frames_with_img[:limit]]
        overlay_bytes = read_att(plan.overlayUrl) if plan.overlayUrl else None
        under_wm_bytes = read_att(plan.underHeroWatermarkUrl) if plan.underHeroWatermarkUrl else None
        cover_bytes = synthesize_cover_webp(
            shot_bytes,
            layout=plan.layout,
            ratio=plan.ratio,
            accent=plan.accent,
            gap=plan.gap,
            radius=plan.radius,
            overlay_bytes=overlay_bytes,
            under_wm_bytes=under_wm_bytes,
        )
        stored = self.files.check(cover_bytes, 'image/webp', None)
        self.files.write(stored, cover_bytes)
        with conn.transaction():
            att = store.put_attachment(conn, stored)
            conn.execute('INSERT INTO editor_image_uploads(attachment_id) VALUES (%s) ON CONFLICT DO NOTHING', (att['id'],))
            label = f'自动合成封面（{plan.presetName}）.webp' if plan.presetName else '自动合成封面.webp'
            conn.execute('''UPDATE drafts
                            SET cover_kind = 'upload',
                                cover_id = %s,
                                cover_name = %s,
                                cover_attachment_id = %s,
                                cover_frame_id = NULL,
                                cover_photo_id = NULL,
                                cover_synthesized = true,
                                auto_cover = NULL
                            WHERE id = %s''',
                         (uuid4(), label[:300], att['id'], draft.id))

    def _merge_draft_episodes(self, conn, slot: str, stage) -> None:
        loaded = store.load_draft(conn, slot)
        if loaded is None:
            return
        _, _, draft = loaded
        if not draft.mergeEpisodes or len(draft.episodes) < 2:
            return
        if not isinstance(self.media, CacheDirLocator):
            raise HTTPException(503, '原片缓存目录未配置，无法合并分集视频。')
        jobs = PgOriginalJobs(conn)
        asset_ids = [UUID(ep.asset) for ep in draft.episodes]
        unique_ids = sorted(set(asset_ids), key=str)
        with ExitStack() as leases:
            verified_paths = {}
            for aid in unique_ids:
                leases.enter_context(reader(self.db, aid))
                job = jobs.get(aid)
                verified = job['verified'] if job else None
                original = None
                if job and job['state'] == 'ready':
                    try:
                        original = self.media.verified_content(aid, verified, jobs.frozen_identity(aid))
                    except (OriginalDamaged, OriginalUnverified):
                        pass
                if original is None:
                    raise HTTPException(409, '合并分集时部分原片缓存不可读，请重试。')
                verified_paths[aid] = original.path
            stage(f'正在拼接 {len(draft.episodes)} 个分集为单集视频')
            created = create_merged_asset(
                conn,
                self.media.root,
                [verified_paths[aid] for aid in asset_ids],
                title=draft.title,
                submitted=True,
            )

        first_ep = draft.episodes[0]
        merged_id = str(created['asset_id'])
        with conn.transaction():
            conn.execute(
                '''INSERT INTO editor_image_uploads(attachment_id)
                   SELECT image_attachment_id FROM frames
                   WHERE draft_id = %s AND source_kind = 'frame' AND image_attachment_id IS NOT NULL
                   ON CONFLICT DO NOTHING''',
                (draft.id,),
            )
            conn.execute(
                '''UPDATE frames
                   SET episode_id = %s,
                       asset_id = %s,
                       ms = NULL,
                       origin_id = NULL,
                       source_kind = 'upload',
                       file_name = COALESCE(file_name, '合并截帧-' || (position + 1) || '.jpg')
                   WHERE draft_id = %s AND source_kind = 'frame' ''',
                (first_ep.id, merged_id, draft.id),
            )
            conn.execute(
                '''UPDATE frames
                   SET episode_id = %s, asset_id = %s
                   WHERE draft_id = %s AND source_kind = 'upload' ''',
                (first_ep.id, merged_id, draft.id),
            )
            conn.execute(
                '''UPDATE frames
                   SET episode_id = %s
                   WHERE draft_id = %s AND source_kind = 'photo' ''',
                (first_ep.id, draft.id),
            )
            conn.execute('DELETE FROM episodes WHERE draft_id = %s AND id <> %s', (draft.id, first_ep.id))
            conn.execute('UPDATE episodes SET asset_id = %s, title = %s WHERE id = %s',
                         (merged_id, draft.title, first_ep.id))
            conn.execute('UPDATE drafts SET merge_episodes = false WHERE id = %s', (draft.id,))

    def process(self, conn, row, key):
        if not row.get('storage_plan'):
            raise HTTPException(409,'历史准备任务缺少冻结的存储身份，待核对。')
        from .publish_jobs.snapshot import Settings
        from .r2_resolver import require_delivery_mode
        config = Settings.model_validate(row['storage_plan'])
        try:
            require_delivery_mode(config,row['make_public'])
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from None
        def stage(text):
            conn.execute('UPDATE publish_preparations SET stage=%s WHERE work_id=%s AND version=%s', (text, *key))

        jobs = PgOriginalJobs(conn)
        waiting = row['waiting_for']
        if waiting:
            job = jobs.get(waiting)
            if job and job['state'] in ('queued', 'claimed'):
                if datetime.now(timezone.utc) - row['waiting_since'] > timedelta(hours=2):
                    raise HTTPException(409, '原片下载等待超时，请检查采集进程后重试。')
                conn.execute("UPDATE publish_preparations SET due=now()+interval '4 seconds' WHERE work_id=%s AND version=%s", key)
                return
        _, _, draft = store.load_draft(conn, row['slot'])
        if not self._prepare_photos(conn, draft, key, stage):
            return
        if draft.mode == 'album':
            stage('核对相册图片与发布配置')
            token = self.active.current.set(self.load_settings())
            try:
                self.finish(row)
            finally:
                self.active.current.reset(token)
            return
        if self.media is None:
            raise HTTPException(503, '请先配置原片缓存目录。')
        intake = PgIntakeStore(conn)
        self.sources.refresh(self.source_store.all())
        app = None
        relay = None
        for number, episode in enumerate(draft.episodes, 1):
            if self.stop.is_set():
                return
            stage(f'第 {number} 集 · 获取并核验原片')
            try:
                asset = UUID(episode.asset)
            except ValueError:
                raise HTTPException(422, '分集未绑定有效的服务端素材。') from None
            if str(asset) != episode.asset:
                raise HTTPException(422, '请重新选择已登记的素材。')
            asset_obj = intake.asset(asset)
            if asset_obj is None or asset_obj.trashed:
                raise LookupError('素材不存在或已移除。')
            with reader(self.db, asset):
                if asset_obj.origin == 'merged':
                    job = jobs.get(asset)
                    verified = job['verified'] if job else None
                    original = None
                    if job and job['state'] == 'ready':
                        try:
                            original = self.media.verified_content(asset, verified, jobs.frozen_identity(asset))
                        except (OriginalDamaged, OriginalUnverified):
                            pass
                    if original is None:
                        raise HTTPException(409, f'第 {number} 集本地合并视频的原片缓存已丢失，请重新合并。')
                else:
                    if app is None:
                        app = telegram_application.load(self.db)
                    if not app.enabled or not app.relay:
                        raise HTTPException(503, '请先启用 Telegram 并配置中转频道和原片缓存。')
                    if relay is None:
                        relay = relay_channel(int(app.relay))
                    with jobs.recovery_request(asset):
                        job = jobs.get(asset)
                        verified = job['verified'] if job else None
                        original_target(intake, self.sources, relay, asset, verified=verified)
                        original = None
                        if job and job['state'] == 'ready':
                            try:
                                original = self.media.verified_content(asset, verified, jobs.frozen_identity(asset))
                            except (OriginalDamaged, OriginalUnverified):
                                pass
                        if original is None:
                            if row['waiting_for'] == asset:
                                if not job or job['state'] not in ('queued', 'claimed'):
                                    raise HTTPException(409, (job or {}).get('error') or '原片获取失败，核对中转回执后重试。')
                            else:
                                jobs.request(asset)
                            conn.execute("""UPDATE publish_preparations SET waiting_for=%s,
                                            waiting_since=CASE WHEN waiting_for=%s THEN waiting_since ELSE now() END,
                                            due=now()+interval '4 seconds' WHERE work_id=%s AND version=%s""",
                                         (asset, asset, *key))
                            return
                checksum = original.verify_checksum(reuse=True)
                for frame in draft.frames:
                    if frame.episode != episode.id or frame.originId or frame.source in ('upload', 'photo'):
                        continue
                    if self.stop.is_set():
                        return
                    hours, rest = divmod(frame.ms, 3_600_000)
                    minutes, rest = divmod(rest, 60_000)
                    stamp = f'{minutes:02}:{rest / 1000:06.3f}'.rstrip('0').rstrip('.')
                    if hours:
                        stamp = f'{hours:02}:{stamp}'
                    stage(f'第 {number} 集 · 截帧 {stamp}')
                    try:
                        image = frame_jpeg(original.path, frame.ms)
                    except NoFrameError:
                        raise NoFrameError(f'第 {number} 集原片在 {stamp} 没有画面，请点击该时间点修改或移除。') from None
                    original.verify_checksum(reuse=True)
                    origin, url = self.record_frame(asset, checksum, original.size, frame.ms, image)
                    conn.execute('''UPDATE frames SET origin_id=%s,image_attachment_id=%s
                                    WHERE draft_id=%s AND id=%s AND origin_id IS NULL''',
                                 (UUID(origin), attachment_id(url), draft.id, frame.id))
        self._synthesize_auto_cover(conn, row['slot'], stage)
        self._merge_draft_episodes(conn, row['slot'], stage)
        stage('核对图片去向与发布配置')
        _, _, draft = store.load_draft(conn, row['slot'])
        if app is not None:
            latest = telegram_application.load(self.db)
            if not latest.enabled or latest.relay != app.relay:
                raise HTTPException(409, '中转配置发生变化，请重新核对原片。')
        self.sources.refresh(self.source_store.all())
        for episode in draft.episodes:
            asset = UUID(episode.asset)
            asset_obj = intake.asset(asset)
            if asset_obj is not None and asset_obj.origin == 'merged':
                continue
            if relay is None:
                latest_app = telegram_application.load(self.db)
                if not latest_app.enabled or not latest_app.relay:
                    raise HTTPException(503, '请先启用 Telegram 并配置中转频道和原片缓存。')
                relay = relay_channel(int(latest_app.relay))
            job = jobs.get(asset)
            original_target(intake, self.sources, relay, asset, verified=job['verified'] if job else None)
        token = self.active.current.set(self.load_settings())
        try:
            self.finish(row)
        finally:
            self.active.current.reset(token)
