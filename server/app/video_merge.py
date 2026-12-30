"""多条短视频拼接合成：FFmpeg 无损/黑边适配转码、本地成片入库、后台任务与接口。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import telegram_application
from .assets_api import CacheDirLocator, SourceIndex
from .frames import VIDEO_FORMATS, video_timeline_ms
from .intake import PgIntakeStore
from .library_cleanup import reader
from .media_preview.original import OriginalDamaged, OriginalUnverified, PreviewFailed
from .telegram.jobs import PgOriginalJobs
from .telegram.originals import CacheRejected, original_target, relay_channel
from .telegram.runtime import SourceDenied

log = logging.getLogger(__name__)

MAX_MERGE_VIDEOS = 50
MAX_CANVAS_EDGE = 1920
COPY_CODECS = frozenset({'h264', 'hevc', 'vp9', 'av1'})


class VideoMergeError(RuntimeError):
    pass


@dataclass(frozen=True)
class VideoProbe:
    codec: str
    width: int
    height: int
    rotation: int
    pix_fmt: str
    fps: float
    sar: str
    duration_ms: int
    has_audio: bool
    audio_codec: str | None
    sample_rate: int | None
    channels: int | None


def _parse_fps(value: str | None) -> float:
    if not value or value in ('0/0', 'N/A'):
        return 0.0
    if '/' in value:
        num_s, den_s = value.split('/', 1)
        try:
            num, den = float(num_s), float(den_s)
        except ValueError:
            return 0.0
        if den <= 0 or num <= 0:
            return 0.0
        fps = num / den
    else:
        try:
            fps = float(value)
        except ValueError:
            return 0.0
    return fps if 1.0 <= fps <= 120.0 else 0.0


def _rotation_of(stream: dict) -> int:
    tags = stream.get('tags') or {}
    raw = tags.get('rotate')
    if raw is None:
        for side in stream.get('side_data_list') or ():
            if isinstance(side, dict) and side.get('rotation') is not None:
                raw = side['rotation']
                break
    try:
        angle = int(round(float(raw))) % 360 if raw is not None else 0
    except (TypeError, ValueError):
        angle = 0
    return angle


def _probe_video(path: Path) -> VideoProbe:
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
             '-format_whitelist', VIDEO_FORMATS,
             '-show_entries',
             'stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,pix_fmt,'
             'sample_rate,channels,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation:'
             'format=duration',
             '-of', 'json', str(path.absolute())],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=30, text=True,
        )
        info = json.loads(result.stdout)
    except (subprocess.SubprocessError, ValueError) as exc:
        raise VideoMergeError(f'无法读取视频流参数：{path.name}') from exc

    streams = info.get('streams') or []
    vstream = next((s for s in streams if s.get('codec_type') == 'video'), None)
    if vstream is None:
        raise VideoMergeError(f'文件不包含视频轨：{path.name}')
    astream = next((s for s in streams if s.get('codec_type') == 'audio'), None)

    width = int(vstream.get('width') or 0)
    height = int(vstream.get('height') or 0)
    if width <= 0 or height <= 0:
        raise VideoMergeError(f'无法识别视频画面尺寸：{path.name}')
    rotation = _rotation_of(vstream)
    if rotation in (90, 270):
        width, height = height, width

    fps = _parse_fps(vstream.get('avg_frame_rate')) or _parse_fps(vstream.get('r_frame_rate')) or 30.0
    sar = str(vstream.get('sample_aspect_ratio') or '1:1')
    if sar in ('0:1', 'N/A', ''):
        sar = '1:1'
    duration_ms = video_timeline_ms(path)

    sample_rate = None
    channels = None
    if astream is not None:
        try:
            sample_rate = int(astream.get('sample_rate') or 0) or None
        except (TypeError, ValueError):
            sample_rate = None
        try:
            channels = int(astream.get('channels') or 0) or None
        except (TypeError, ValueError):
            channels = None

    return VideoProbe(
        codec=str(vstream.get('codec_name') or ''),
        width=width,
        height=height,
        rotation=rotation,
        pix_fmt=str(vstream.get('pix_fmt') or ''),
        fps=fps,
        sar=sar,
        duration_ms=duration_ms,
        has_audio=astream is not None,
        audio_codec=str(astream.get('codec_name') or '') if astream is not None else None,
        sample_rate=sample_rate,
        channels=channels,
    )


def _can_stream_copy(probes: Sequence[VideoProbe]) -> bool:
    first = probes[0]
    if first.codec not in COPY_CODECS or first.rotation != 0 or not first.pix_fmt or first.sar != '1:1':
        return False
    for p in probes[1:]:
        if (p.codec != first.codec or p.width != first.width or p.height != first.height
                or p.rotation != 0 or p.pix_fmt != first.pix_fmt or p.sar != '1:1'
                or abs(p.fps - first.fps) > 0.05):
            return False
        if p.has_audio != first.has_audio:
            return False
        if first.has_audio and (p.audio_codec != first.audio_codec or p.sample_rate != first.sample_rate
                                or p.channels != first.channels):
            return False
    return True


def _even(value: float, minimum: int = 2) -> int:
    n = int(round(value))
    n = max(minimum, n - (n % 2))
    return n


def _pick_canvas(probes: Sequence[VideoProbe]) -> tuple[int, int, int]:
    """跟随首条视频的横竖屏方向，取同方向片段中的最大画幅（长边上限 1920），偶数对齐。"""
    first = probes[0]
    first_landscape = first.width >= first.height
    same_orient = [p for p in probes if (p.width >= p.height) == first_landscape]
    best = max(same_orient, key=lambda p: p.width * p.height)
    w, h = float(best.width), float(best.height)
    long_edge = max(w, h)
    if long_edge > MAX_CANVAS_EDGE:
        scale = MAX_CANVAS_EDGE / long_edge
        w *= scale
        h *= scale
    fps = int(round(min(60.0, max(24.0, first.fps))))
    return _even(w, 320), _even(h, 320), fps


def _concat_escape(path: Path) -> str:
    return str(path.absolute()).replace("'", "'\\''")


def _run_stream_copy(inputs: Sequence[Path], tmp_out: Path, ffmpeg: str) -> bool:
    with TemporaryDirectory(prefix='wvb-concat-') as tmp_dir:
        list_file = Path(tmp_dir) / 'list.txt'
        list_file.write_text(''.join(f"file '{_concat_escape(p)}'\n" for p in inputs), encoding='utf-8')
        result = subprocess.run(
            [ffmpeg, '-nostdin', '-v', 'error', '-f', 'concat', '-safe', '0',
             '-i', str(list_file), '-c', 'copy', '-movflags', '+faststart', '-y', str(tmp_out)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300,
        )
        return result.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0


def _run_transcode_pad(inputs: Sequence[Path], probes: Sequence[VideoProbe], tmp_out: Path, ffmpeg: str) -> None:
    """统一转码为 H.264 + AAC MP4，不同分辨率/横竖屏按比例缩放并补黑边（不裁切画面），无音轨自动补静音。"""
    width, height, fps = _pick_canvas(probes)
    any_audio = any(p.has_audio for p in probes)

    cmd: list[str] = [ffmpeg, '-nostdin', '-v', 'error', '-threads', '2', '-filter_threads', '1']
    for path in inputs:
        cmd.extend(['-i', str(path.absolute())])

    filters: list[str] = []
    concat_inputs: list[str] = []
    for idx, probe in enumerate(probes):
        filters.append(
            f'[{idx}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,'
            f'setsar=1,fps={fps},format=yuv420p[v{idx}]'
        )
        concat_inputs.append(f'[v{idx}]')
        if any_audio:
            if probe.has_audio:
                filters.append(
                    f'[{idx}:a:0]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,'
                    f'aresample=async=1:first_pts=0[a{idx}]'
                )
            else:
                dur_sec = max(0.05, probe.duration_ms / 1000.0)
                filters.append(
                    f'anullsrc=channel_layout=stereo:sample_rate=48000,'
                    f'atrim=0:{dur_sec:.6f},asetpts=PTS-STARTPTS[a{idx}]'
                )
            concat_inputs.append(f'[a{idx}]')

    n = len(probes)
    if any_audio:
        filters.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[vout][aout]")
    else:
        filters.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=0[vout]")

    cmd.extend(['-filter_complex', ';'.join(filters), '-map', '[vout]'])
    if any_audio:
        cmd.extend(['-map', '[aout]', '-c:a', 'aac', '-b:a', '128k', '-ac', '2', '-ar', '48000'])
    cmd.extend([
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '21', '-pix_fmt', 'yuv420p',
        '-threads:v', '2', '-x264-params', 'rc-lookahead=10:ref=1',
        '-movflags', '+faststart', '-y', str(tmp_out),
    ])

    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
    if result.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
        err = result.stderr.decode('utf-8', errors='replace').strip().splitlines()
        tail = err[-1] if err else 'FFmpeg 转码拼接失败'
        raise VideoMergeError(f'视频拼接失败：{tail[:240]}')


def merge_video_files(inputs: Sequence[Path], output: Path, *, ffmpeg: str = 'ffmpeg') -> dict:
    """将多条视频文件按顺序拼接为单个 MP4，返回文件与校验信息。"""
    if not 2 <= len(inputs) <= MAX_MERGE_VIDEOS:
        raise VideoMergeError(f'需要选择 2～{MAX_MERGE_VIDEOS} 条视频进行合并。')
    for path in inputs:
        if not path.is_file():
            raise VideoMergeError(f'原片文件不存在：{path.name}')

    probes = [_probe_video(p) for p in inputs]
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output.parent / f'.wvb-merge-{uuid4().hex}.mp4'
    mode = 'transcode'
    try:
        copied = False
        if _can_stream_copy(probes):
            copied = _run_stream_copy(inputs, tmp_out, ffmpeg)
            if copied:
                mode = 'copy'
            else:
                tmp_out.unlink(missing_ok=True)
        if not copied:
            _run_transcode_pad(inputs, probes, tmp_out, ffmpeg)

        duration_ms = video_timeline_ms(tmp_out)
        size = tmp_out.stat().st_size
        with tmp_out.open('rb') as handle:
            checksum = file_digest(handle, 'sha256').hexdigest()
        os.replace(tmp_out, output)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise

    return {
        'path': output,
        'checksum': checksum,
        'size': size,
        'duration_ms': duration_ms,
        'extension': '.mp4',
        'mode': mode,
    }


def _safe_filename(title: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', ' ', title).strip()
    cleaned = re.sub(r'\s+', ' ', cleaned) or '合并视频'
    stem = cleaned[:290].rstrip('. ') or '合并视频'
    return f'{stem}.mp4'


def create_merged_asset(
    conn,
    cache_dir: Path,
    inputs: Sequence[Path],
    *,
    title: str,
    submitted: bool = False,
) -> dict:
    """拼接视频文件并在数据库登记为一条本地合并视频素材（origin='merged'），原片即刻就绪。"""
    clean_title = title.strip()[:300] or '合并视频'
    new_asset_id = uuid4()
    out_path = cache_dir / f'{new_asset_id}.mp4'
    info = merge_video_files(inputs, out_path)
    verified = {
        'checksum': info['checksum'],
        'size': info['size'],
        'duration_ms': info['duration_ms'],
        'extension': '.mp4',
        'local_merged': True,
    }
    try:
        with conn.transaction():
            conn.execute(
                '''INSERT INTO intake_assets
                   (id, origin, media_kind, file_name, caption, size_bytes, duration_ms, submitted_at)
                   VALUES (%s, 'merged', 'video', %s, %s, %s, %s, CASE WHEN %s THEN now() ELSE NULL END)''',
                (new_asset_id, _safe_filename(clean_title), clean_title,
                 info['size'], info['duration_ms'], submitted),
            )
            conn.execute(
                '''INSERT INTO telegram_original_jobs (asset_id, state, verified)
                   VALUES (%s, 'ready', %s)''',
                (new_asset_id, Jsonb(verified)),
            )
    except BaseException:
        out_path.unlink(missing_ok=True)
        raise
    return {
        'asset_id': new_asset_id,
        'title': clean_title,
        **info,
    }


def _job_json(row: dict) -> dict:
    return {
        'id': str(row['id']),
        'title': row['title'],
        'assetIds': list(row['source_asset_ids'] or []),
        'state': row['state'],
        'stage': row['stage'],
        'error': row['error'],
        'resultAssetId': str(row['result_asset_id']) if row['result_asset_id'] else None,
        'createdAt': row['created_at'].isoformat(),
        'updatedAt': row['updated_at'].isoformat(),
    }


class CreateMergeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = Field(min_length=1, max_length=300)
    assetIds: list[UUID] = Field(min_length=2, max_length=MAX_MERGE_VIDEOS)


class VideoMergeWorker:
    """后台异步处理素材库多选合并任务：按需自动拉取原片缓存，再调用 FFmpeg 拼接生成新素材。"""

    def __init__(self, db, media, sources, source_store):
        self.db = db
        self.media = media
        self.sources = sources
        self.source_store = source_store
        self.stop = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def start(self):
        self.stop.clear()
        self.task = asyncio.create_task(self.run())

    async def shutdown(self):
        self.stop.set()
        if self.task is not None:
            await self.task

    async def run(self):
        while not self.stop.is_set():
            try:
                if await asyncio.to_thread(self.tick):
                    continue
            except Exception as exc:
                log.warning('Video merge queue unavailable: %s', type(exc).__name__)
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    def tick(self) -> bool:
        with self.db() as conn:
            rows = conn.execute(
                """SELECT id FROM video_merge_jobs
                   WHERE state IN ('queued', 'running') AND due <= now()
                   ORDER BY due, created_at LIMIT 8"""
            ).fetchall()
            for candidate in rows:
                job_id = candidate['id']
                if not conn.execute(
                    'SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS ok',
                    (f'wvb-video-merge:{job_id}',),
                ).fetchone()['ok']:
                    continue
                row = conn.execute(
                    """SELECT * FROM video_merge_jobs
                       WHERE id = %s AND state IN ('queued', 'running') AND due <= now()""",
                    (job_id,),
                ).fetchone()
                if not row:
                    continue
                try:
                    self.process(conn, row)
                except Exception as exc:
                    if isinstance(exc, HTTPException):
                        reason = str(exc.detail)
                    elif isinstance(exc, (VideoMergeError, CacheRejected, SourceDenied, PreviewFailed)):
                        reason = str(exc)
                    elif isinstance(exc, LookupError):
                        reason = '所选视频素材不存在或已移除。'
                    elif isinstance(exc, subprocess.TimeoutExpired):
                        reason = '视频拼接超时，请减少片段数量或稍后重试。'
                    elif isinstance(exc, (ValueError, subprocess.SubprocessError, OSError)):
                        reason = '无法读取或拼接原片，请检查原片缓存和 FFmpeg。'
                    else:
                        log.exception('Video merge job %s failed unexpectedly', job_id)
                        reason = '后台合并暂时不可用，请重试。'
                    conn.execute(
                        """UPDATE video_merge_jobs
                           SET state = 'failed', stage = '合并失败', error = %s,
                               waiting_for = NULL, updated_at = now()
                           WHERE id = %s AND state IN ('queued', 'running')""",
                        (reason[:600], job_id),
                    )
                return True
        return False

    def process(self, conn, row: dict) -> None:
        job_id = row['id']
        if not isinstance(self.media, CacheDirLocator):
            raise HTTPException(503, '原片缓存目录未配置，无法合并视频。')

        def set_stage(text: str) -> None:
            conn.execute(
                "UPDATE video_merge_jobs SET state = 'running', stage = %s, updated_at = now() WHERE id = %s",
                (text, job_id),
            )

        jobs = PgOriginalJobs(conn)
        waiting = row['waiting_for']
        if waiting:
            orig_job = jobs.get(waiting)
            if orig_job and orig_job['state'] in ('queued', 'claimed'):
                if row['waiting_since'] and datetime.now(timezone.utc) - row['waiting_since'] > timedelta(hours=2):
                    raise HTTPException(409, '原片下载等待超时，请检查采集进程后重试。')
                conn.execute(
                    "UPDATE video_merge_jobs SET due = now() + interval '4 seconds', updated_at = now() WHERE id = %s",
                    (job_id,),
                )
                return

        asset_ids = [UUID(item) for item in (row['source_asset_ids'] or [])]
        if not 2 <= len(asset_ids) <= MAX_MERGE_VIDEOS:
            raise VideoMergeError('合并任务包含的素材数量无效。')

        intake = PgIntakeStore(conn)
        self.sources.refresh(self.source_store.all())
        relay = None
        app = None
        total = len(asset_ids)

        # 第一阶段：逐条检查原片缓存；未缓存的素材自动触发拉取并让出连接，避免占着读锁等下载。
        unique_ids = sorted(set(asset_ids), key=str)
        seen: set[UUID] = set()
        for index, asset_id in enumerate(asset_ids, 1):
            if self.stop.is_set():
                return
            if asset_id in seen:
                continue
            seen.add(asset_id)
            asset = intake.asset(asset_id)
            if asset is None or asset.trashed or asset.media.kind != 'video':
                raise LookupError('所选视频素材不存在或已移除。')

            if asset.origin == 'merged':
                with reader(self.db, asset_id):
                    orig_job = jobs.get(asset_id)
                    verified = orig_job['verified'] if orig_job else None
                    original = None
                    if orig_job and orig_job['state'] == 'ready':
                        try:
                            original = self.media.verified_content(asset_id, verified, jobs.frozen_identity(asset_id))
                        except (OriginalDamaged, OriginalUnverified):
                            pass
                    if original is None:
                        raise HTTPException(409, f'第 {index} 条本地合并视频的原片缓存已丢失，无法再次合并。')
                continue

            if app is None:
                app = telegram_application.load(self.db)
            if not app.enabled or not app.relay:
                raise HTTPException(503, '请先启用 Telegram 并配置中转频道，用于自动拉取未缓存的原片。')
            if relay is None:
                relay = relay_channel(int(app.relay))

            with reader(self.db, asset_id):
                with jobs.recovery_request(asset_id):
                    orig_job = jobs.get(asset_id)
                    verified = orig_job['verified'] if orig_job else None
                    original_target(intake, self.sources, relay, asset_id, verified=verified)
                    original = None
                    if orig_job and orig_job['state'] == 'ready':
                        try:
                            original = self.media.verified_content(asset_id, verified, jobs.frozen_identity(asset_id))
                        except (OriginalDamaged, OriginalUnverified):
                            pass
                    if original is None:
                        if row['waiting_for'] == asset_id:
                            if not orig_job or orig_job['state'] not in ('queued', 'claimed'):
                                raise HTTPException(409, (orig_job or {}).get('error') or f'第 {index} 条原片获取失败，请核对中转回执后重试。')
                        else:
                            jobs.request(asset_id)
                        conn.execute(
                            """UPDATE video_merge_jobs
                               SET state = 'running', stage = %s, waiting_for = %s,
                                   waiting_since = CASE WHEN waiting_for = %s THEN waiting_since ELSE now() END,
                                   due = now() + interval '4 seconds', updated_at = now()
                               WHERE id = %s""",
                            (f'正在拉取第 {index}/{total} 条原片缓存', asset_id, asset_id, job_id),
                        )
                        return

        # 第二阶段：全部原片已就绪，统一持读锁复核并执行 FFmpeg 拼接。
        with ExitStack() as leases:
            verified_paths: dict[UUID, Path] = {}
            for aid in unique_ids:
                leases.enter_context(reader(self.db, aid))
                orig_job = jobs.get(aid)
                verified = orig_job['verified'] if orig_job else None
                original = None
                if orig_job and orig_job['state'] == 'ready':
                    try:
                        original = self.media.verified_content(aid, verified, jobs.frozen_identity(aid))
                    except (OriginalDamaged, OriginalUnverified):
                        pass
                if original is None:
                    raise HTTPException(409, '原片缓存已变化，请重试合并。')
                verified_paths[aid] = original.path

            if self.stop.is_set():
                return

            set_stage(f'正在拼接 {total} 条视频（自动适配画幅）')
            inputs = [verified_paths[aid] for aid in asset_ids]
            created = create_merged_asset(conn, self.media.root, inputs, title=row['title'], submitted=False)

        conn.execute(
            """UPDATE video_merge_jobs
               SET state = 'ready', stage = %s, result_asset_id = %s,
                   waiting_for = NULL, error = NULL, updated_at = now()
               WHERE id = %s""",
            (f"合并完成（{'无损拼接' if created['mode'] == 'copy' else '画幅适配转码'}）",
             created['asset_id'], job_id),
        )


def video_merge_router(db, sources, require_operator, media) -> APIRouter:
    router = APIRouter(prefix='/api/video-merges', dependencies=[Depends(require_operator)])
    source_index = SourceIndex(sources)

    @router.get('')
    def list_merges():
        with db() as conn:
            rows = conn.execute(
                'SELECT * FROM video_merge_jobs ORDER BY created_at DESC LIMIT 20'
            ).fetchall()
        return {'items': [_job_json(row) for row in rows]}

    @router.get('/{job_id}')
    def get_merge(job_id: UUID):
        with db() as conn:
            row = conn.execute('SELECT * FROM video_merge_jobs WHERE id = %s', (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, '没有这项视频合并任务。')
        return _job_json(row)

    @router.post('', status_code=202)
    def create_merge(body: CreateMergeRequest):
        if not isinstance(media, CacheDirLocator):
            raise HTTPException(503, '原片缓存目录未配置，暂时无法合并视频。')
        title = body.title.strip()
        if not title:
            raise HTTPException(422, '请填写合并后的视频标题。')
        with db() as conn:
            intake = PgIntakeStore(conn)
            for asset_id in dict.fromkeys(body.assetIds):
                asset = intake.asset(asset_id)
                if asset is None or asset.trashed:
                    raise HTTPException(404, '所选视频素材不存在或已移除。')
                if asset.media.kind != 'video':
                    raise HTTPException(422, '只有视频素材可以参与合并。')
                if reason := source_index.unreadable(asset):
                    raise HTTPException(403, reason)
            job_id = uuid4()
            with conn.transaction():
                row = conn.execute(
                    '''INSERT INTO video_merge_jobs (id, title, source_asset_ids, state, stage)
                       VALUES (%s, %s, %s, 'queued', '等待合并')
                       RETURNING *''',
                    (job_id, title, Jsonb([str(aid) for aid in body.assetIds])),
                ).fetchone()
        return _job_json(row)

    @router.post('/{job_id}/retry', status_code=202)
    def retry_merge(job_id: UUID):
        with db() as conn:
            row = conn.execute(
                """UPDATE video_merge_jobs
                   SET state = 'queued', stage = '等待重试', error = NULL,
                       waiting_for = NULL, waiting_since = NULL, due = now(), updated_at = now()
                   WHERE id = %s AND state = 'failed'
                   RETURNING *""",
                (job_id,),
            ).fetchone()
            if row is None:
                existing = conn.execute('SELECT state FROM video_merge_jobs WHERE id = %s', (job_id,)).fetchone()
                if existing is None:
                    raise HTTPException(404, '没有这项视频合并任务。')
                raise HTTPException(409, '只有失败的合并任务可以重试。')
        return _job_json(row)

    @router.delete('/{job_id}', status_code=204)
    def dismiss_merge(job_id: UUID):
        with db() as conn:
            row = conn.execute(
                "DELETE FROM video_merge_jobs WHERE id = %s AND state IN ('ready', 'failed') RETURNING id",
                (job_id,),
            ).fetchone()
            if row is None:
                existing = conn.execute('SELECT state FROM video_merge_jobs WHERE id = %s', (job_id,)).fetchone()
                if existing is None:
                    raise HTTPException(404, '没有这项视频合并任务。')
                raise HTTPException(409, '合并任务正在执行，暂不能移除记录。')
        return None

    return router
