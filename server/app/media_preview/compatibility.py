"""本机兼容预览缓存。工作槽由文件锁保护，可在共享同一目录的 API 进程之间复用。"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from ..frames import VIDEO_FORMATS, video_timeline_ms
from .original import OriginalContent, PreviewFailed
from .retention import PROXY_CACHE_BYTES, RETENTION_SECONDS, RetainedMedia, cache_files, reclamation_order, try_cache_lock

_KEY = r'[0-9a-f-]{36}-[0-9a-f]{64}'
_READY = re.compile(rf'{_KEY}-([1-9][0-9]{{0,7}})\.mp4')
_INTERRUPTED = '兼容预览准备中断，请重试。'


@dataclass(frozen=True, slots=True)
class PreparedPreview:
    path: Path
    size: int
    duration_ms: int


def _encode(original: Path, output: Path, size_limit: int, timeout: int, lock: BinaryIO) -> None:
    # 父进程被强制终止时，POSIX 子进程仍持有槽，避免新任务复用它正在写的暂存文件。
    inherit_lock = {'pass_fds': (lock.fileno(),)} if os.name != 'nt' else {}
    subprocess.run([
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-copyts', '-start_at_zero',
        '-protocol_whitelist', 'file', '-format_whitelist', VIDEO_FORMATS, '-threads', '2',
        '-i', str(original.absolute()), '-map', '0:V:0', '-map', '0:a:0?', '-map_metadata', '-1', '-map_chapters', '-1',
        '-filter_threads', '1', '-vf',
        "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
        '-maxrate', '2500k', '-bufsize', '5000k', '-threads:v', '2',
        '-fps_mode', 'passthrough', '-enc_time_base:v', '1/1000', '-c:a', 'aac', '-ac', '2', '-b:a', '128k',
        '-avoid_negative_ts', 'disabled', '-movflags', '+faststart', '-fs', str(size_limit),
        '-f', 'mp4', '-y', str(output.absolute()),
    ], check=True, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **inherit_lock)


class CompatibilityPreviews:
    def __init__(self, root: Path, *, max_original_bytes: int = 2 * 1024**3,
                 max_preview_bytes: int = 256 * 1024**2, max_cache_bytes: int = PROXY_CACHE_BYTES,
                 encode_timeout: int = 180):
        self.root = root
        self._slot = root / 'prepare.lock'
        self._max_original_bytes = max_original_bytes
        self._max_preview_bytes = max_preview_bytes
        self._max_cache_bytes = max_cache_bytes
        self._encode_timeout = encode_timeout

    def try_read(self, path: Path) -> BinaryIO | None:
        return self._try_usage(path, shared=True)

    def _try_usage(self, path: Path, *, shared: bool) -> BinaryIO | None:
        # 固定数量的槽兼顾跨进程互斥和缓存目录的元数据占用。
        bucket = int(sha256(path.name.encode()).hexdigest()[:2], 16) % 64
        return try_cache_lock(self.root / f'use-{bucket:02d}.lock', shared=shared)

    def prepared(self, key: str) -> PreparedPreview | None:
        for path in self.root.glob(f'{key}-*.mp4'):
            match = _READY.fullmatch(path.name)
            if match and not path.is_symlink() and path.is_file():
                size = path.stat().st_size
                if 0 < size < self._max_preview_bytes:
                    return PreparedPreview(path, size, int(match[1]))
        return None

    def status(self, original: OriginalContent, key: str, *, prepare: bool, in_use: bool = False,
               reclaimable=lambda _: nullcontext(False), reader_lease=nullcontext) -> dict:
        if original.size > self._max_original_bytes:
            return self._state('unavailable', '原片超过兼容预览允许的大小。')
        if ready := self.prepared(key):
            if in_use:
                lease = self.try_read(ready.path)
                if lease is None:
                    return self._state('busy')
                with lease:
                    os.utime(ready.path, None)
            return self._state('ready', durationMs=ready.duration_ms)
        staging = self.root / f'{key}.part'
        failed = self.root / f'{key}.failed'
        if prepare:
            self.root.mkdir(parents=True, exist_ok=True)
        elif not staging.exists():
            return self._idle_status(key, failed)

        lock = try_cache_lock(self._slot)
        if lock is None:
            if staging.exists():
                return self._state('preparing')
            return self._idle_status(key, failed, otherwise='busy' if prepare else 'missing')
        try:
            if not prepare:
                return self._idle_status(key, failed, interrupted=staging.exists())
            if ready := self.prepared(key):
                return self._state('ready', durationMs=ready.duration_ms)
            if not self._reserve_space(reclaimable):
                return self._state('unavailable', '兼容预览缓存配额不足，受保护的媒体已保留。')
            failed.unlink(missing_ok=True)
            staging.touch(exist_ok=False)
            leases = ExitStack()
            try:
                leases.enter_context(reader_lease())
                def prepare_locked():
                    with leases:
                        self._prepare(original, key, staging, failed, slot)
                slot = lock
                threading.Thread(target=prepare_locked,
                                 name='wvb-compat-preview', daemon=False).start()
            except BaseException:
                leases.close()
                staging.unlink(missing_ok=True)
                raise
            lock = None  # 工作线程持有槽，直到转码和文件发布都已结束。
            return self._state('preparing')
        finally:
            if lock is not None:
                lock.close()

    def _idle_status(self, key: str, failed: Path, *, otherwise='missing', interrupted=False) -> dict:
        if ready := self.prepared(key):
            return self._state('ready', durationMs=ready.duration_ms)
        if failed.is_file() and not failed.is_symlink():
            with failed.open(encoding='utf-8') as file:
                return self._state('failed', file.read(256))
        if interrupted:
            return self._state('failed', _INTERRUPTED)
        return self._state(otherwise)

    @staticmethod
    def _state(state: str, error: str | None = None, **data) -> dict:
        return {'state': state, 'originalCached': True, **({'error': error} if error else {}), **data}

    def _reserve_space(self, reclaimable) -> bool:
        now = time.time()
        entries = []
        total = 0
        for path, info in cache_files(self.root):
            if re.fullmatch(rf'{_KEY}\.part', path.name):
                # 取得唯一工作槽后，暂存文件只能来自上次中断。
                path.unlink()
            elif re.fullmatch(rf'{_KEY}\.failed', path.name) and now - info.st_mtime > RETENTION_SECONDS:
                path.unlink()
            else:
                total += info.st_size
                if _READY.fullmatch(path.name):
                    entries.append(RetainedMedia(path, info.st_mtime, info.st_size))
        for entry in reclamation_order(entries, now):
            if now - entry.modified <= RETENTION_SECONDS and total + self._max_preview_bytes <= self._max_cache_bytes:
                break
            try:
                lease = self._try_usage(entry.path, shared=False)
                if lease is None:
                    continue
                with lease, reclaimable(entry.path) as permitted:
                    if not permitted or entry.path.stat().st_mtime != entry.modified:
                        continue
                    entry.path.unlink()
            except FileNotFoundError:
                pass
            except PermissionError:
                continue
            total -= entry.size
        return total + self._max_preview_bytes <= self._max_cache_bytes

    def _prepare(self, original: OriginalContent, key: str, staging: Path, failed: Path, lock: BinaryIO) -> None:
        with lock:
            try:
                if original.checksum is not None:
                    original.verify_checksum()
                duration = video_timeline_ms(original.path)
                if duration >= 86_400_000:
                    raise PreviewFailed('原片时长超过兼容预览限制。')
                _encode(original.path, staging, self._max_preview_bytes, self._encode_timeout, lock)
                if not 0 < staging.stat().st_size < self._max_preview_bytes:
                    raise PreviewFailed('兼容预览超过文件大小限制。')
                if abs(video_timeline_ms(staging) - duration) > 120:
                    raise PreviewFailed('兼容预览与原片的时长不符。')
                if not original.still_current():
                    raise PreviewFailed('准备期间原片发生变化，请重试。')
                staging.replace(self.root / f'{key}-{duration}.mp4')
                return
            except PreviewFailed as exc:
                error = str(exc)
            except subprocess.TimeoutExpired:
                error = '兼容预览准备超时，请重试。'
            except FileNotFoundError:
                error = '原片缓存或 FFmpeg 不可用，请检查后重试。'
            except (subprocess.CalledProcessError, OSError, ValueError):
                error = 'FFmpeg 无法生成兼容预览，请检查原片后重试。'
            try:
                staging.write_text(error, encoding='utf-8')
                staging.replace(failed)
            finally:
                staging.unlink(missing_ok=True)
