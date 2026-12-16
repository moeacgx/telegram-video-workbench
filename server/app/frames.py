"""Extract still frames from an original video timeline with FFmpeg."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

VIDEO_FORMATS = 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm'


class NoFrameError(RuntimeError):
    pass


def _probe_video(video: Path) -> tuple[dict, dict]:
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
             '-format_whitelist', VIDEO_FORMATS, '-select_streams', 'V:0',
             '-show_entries', 'stream=duration:format=duration,start_time,format_name',
             '-of', 'json', str(video.absolute())],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=15, text=True)
        probe = json.loads(result.stdout)
        stream, = probe['streams']
        return stream, probe['format']
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        raise ValueError('无法核验原片的时长或视频轨。') from None


def video_duration_ms(video: Path) -> int:
    try:
        stream, container = _probe_video(video)
        duration = stream.get('duration')
        if duration in (None, 'N/A'):
            duration = container['duration']
        duration_ms = round(float(duration) * 1000)
    except (subprocess.SubprocessError, KeyError, TypeError, ValueError, OverflowError):
        raise ValueError('无法核验原片的时长或视频轨。') from None
    if duration_ms <= 0:
        raise ValueError('原片时长必须大于零。')
    return duration_ms


def video_timeline_ms(video: Path) -> int:
    """返回 FFmpeg 默认定位（以容器起始时间为零）所用时间轴的长度。"""
    _, container = _probe_video(video)
    try:
        duration = float(container['duration'])
        if container['format_name'] == 'matroska,webm' and container.get('start_time') not in (None, 'N/A'):
            # Matroska 的容器时长可包含非零起点，需要换算为相对容器起点的时间。
            duration -= float(container['start_time'])
        duration_ms = round(duration * 1000)
        if duration_ms > 0:
            return duration_ms
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    raise ValueError('无法核验视频的原片时间轴。')


def extract_frame(video: Path, timestamp_ms: int, output: Path, *, ffmpeg: str = 'ffmpeg') -> Path:
    if type(timestamp_ms) is not int or timestamp_ms < 0:
        raise ValueError('timestamp_ms must be a nonnegative integer')
    video, output = Path(video), Path(output)
    if not video.is_file():
        raise FileNotFoundError(video)
    output.parent.mkdir(parents=True, exist_ok=True)
    timestamp = f'{timestamp_ms // 1000}.{timestamp_ms % 1000:03d}'
    subprocess.run(
        [ffmpeg, '-nostdin', '-v', 'error', '-ss', timestamp, '-protocol_whitelist', 'file', '-format_whitelist', VIDEO_FORMATS,
         '-i', str(video), '-map', '0:V:0', '-frames:v', '1',
         '-vf', "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease",
         '-q:v', '2', '-y', str(output)],
        check=True, capture_output=True, timeout=15,
    )
    if not output.is_file() or output.stat().st_size == 0:
        raise NoFrameError('FFmpeg did not produce a frame')
    return output


def frame_jpeg(video: Path, timestamp_ms: int) -> bytes:
    if timestamp_ms >= video_timeline_ms(video):
        raise NoFrameError('原片在此时间点没有画面。')
    with TemporaryDirectory(prefix='wvb-frame-') as directory:
        return extract_frame(video, timestamp_ms, Path(directory) / 'frame.jpg').read_bytes()


if __name__ == '__main__':
    # Local development bridge; the Vite server passes only whitelisted sample paths.
    sys.stdout.buffer.write(frame_jpeg(Path(sys.argv[1]), int(sys.argv[2])))
