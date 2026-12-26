from __future__ import annotations

import math
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Callable, Literal

from pydantic import JsonValue

from ..attachments import sniff
from ..publish_jobs import Receipt

_EXT_BY_MIME = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp'}
_JPEG_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
}


class RemoteError(Exception):
    """远端客户端无法给出可验证的结果。异常消息不携带凭据。"""


def _image_dimensions(data: bytes, kind: str) -> tuple[int, int] | None:
    if kind == 'image/png' and len(data) >= 24:
        w, h = struct.unpack('>II', data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    if kind == 'image/jpeg' and len(data) >= 4 and data[:2] == b'\xff\xd8':
        pos = 2
        total = len(data)
        while pos + 4 <= total:
            while pos < total and data[pos] != 0xFF:
                pos += 1
            while pos < total and data[pos] == 0xFF:
                pos += 1
            if pos >= total:
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > total:
                break
            seg_len = struct.unpack('>H', data[pos:pos + 2])[0]
            if seg_len < 2 or pos + seg_len > total:
                break
            if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
                h, w = struct.unpack('>HH', data[pos + 3:pos + 7])
                return (w, h) if w > 0 and h > 0 else None
            pos += seg_len
        return None
    if kind == 'image/webp' and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b'VP8X':
            w = 1 + int.from_bytes(data[24:27], 'little')
            h = 1 + int.from_bytes(data[27:30], 'little')
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b'VP8 ' and len(data) >= 30:
            w, h = struct.unpack('<HH', data[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b'VP8L' and len(data) >= 25:
            bits = struct.unpack('<I', data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h) if w > 0 and h > 0 else None
    return None


def _probe_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        res = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False,
        )
        if res.returncode != 0:
            return None
        parts = res.stdout.decode('ascii', errors='ignore').strip().splitlines()[0].split('x')
        w, h = int(parts[0]), int(parts[1])
        return (w, h) if w > 0 and h > 0 else None
    except Exception:
        return None


def _watermark_filter_complex(img_w: int, img_h: int, stamp_w: int, stamp_h: int, watermark) -> str:
    alpha = max(0.05, min(1.0, watermark.opacity / 100.0))
    margin_x = round(img_w * (watermark.margin / 100.0))
    margin_y = round(img_h * (watermark.margin / 100.0))
    base_span = min(img_w, max(min(img_w, img_h) * 1.35, img_w * 0.72))

    if watermark.mode == 'banner':
        target_w = max(24, round(img_w * min(0.94, max(0.35, watermark.size / 100.0))))
    else:
        target_w = max(24, round(min(img_w * 0.94, base_span * (watermark.size / 100.0))))

    positions: list[tuple[str, str]] = []
    if watermark.mode == 'banner':
        positions.append(('(main_w-overlay_w)/2', '(main_h-overlay_h)/2'))
    elif watermark.mode == 'corner':
        vy, hx = watermark.anchor[0], watermark.anchor[1]
        x = str(margin_x) if hx == 'l' else f'main_w-{margin_x}-overlay_w' if hx == 'r' else '(main_w-overlay_w)/2'
        y = str(margin_y) if vy == 't' else f'main_h-{margin_y}-overlay_h' if vy == 'b' else '(main_h-overlay_h)/2'
        positions.append((x, y))
    elif watermark.mode == 'dual':
        positions.append((str(margin_x), str(margin_y)))
        positions.append((f'main_w-{margin_x}-overlay_w', f'main_h-{margin_y}-overlay_h'))
    else:
        cols = max(2, min(5, int(watermark.density)))
        rows = max(2, min(8, round(cols * (img_h / img_w))))
        step_x = img_w / cols
        step_y = img_h / rows
        target_w = max(24, round(min(step_x * 0.88, target_w)))
        for r in range(rows):
            for c in range(cols):
                offset_x = step_x * 0.35 if r % 2 == 1 else 0.0
                cx = (c + 0.5) * step_x + offset_x - (step_x * 0.5 if offset_x and c == cols - 1 else 0.0)
                cy = (r + 0.5) * step_y
                positions.append((f'{round(cx)}-overlay_w/2', f'{round(cy)}-overlay_h/2'))

    target_h = max(8, round(target_w * (stamp_h / stamp_w)))
    wm_chain = f'[1:v]format=rgba,scale={target_w}:{target_h}:flags=lanczos,colorchannelmixer=aa={alpha:.3f}'
    if watermark.angle:
        rad = watermark.angle * math.pi / 180.0
        wm_chain += f',rotate={rad:.6f}:ow=rotw({rad:.6f}):oh=roth({rad:.6f}):c=0x00000000'

    if len(positions) == 1:
        x, y = positions[0]
        return f'{wm_chain}[wm];[0:v][wm]overlay=x={x}:y={y}:format=auto[out]'

    splits = ''.join(f'[w{i}]' for i in range(len(positions)))
    parts = [f'{wm_chain},split={len(positions)}{splits}']
    current = '[0:v]'
    for i, (x, y) in enumerate(positions):
        nxt = '[out]' if i == len(positions) - 1 else f'[t{i}]'
        parts.append(f'{current}[w{i}]overlay=x={x}:y={y}:format=auto{nxt}')
        current = nxt
    return ';'.join(parts)


def encode_webp(data: bytes, quality: int, *, watermark=None, stamp_bytes: bytes | None = None) -> bytes:
    kind = sniff(data)
    if kind not in _EXT_BY_MIME:
        raise ValueError('图片格式无法转换。')
    if watermark is None and kind == 'image/webp':
        return data
    if watermark is not None:
        if not stamp_bytes or sniff(stamp_bytes) != 'image/png':
            raise ValueError('缺少有效的水印印章 PNG 文件。')
        if sha256(stamp_bytes).hexdigest() != watermark.stamp_sha256:
            raise ValueError('水印印章校验值与冻结版本不一致。')
    try:
        with tempfile.TemporaryDirectory(prefix='wvb-webp-') as tmp:
            tmp_dir = Path(tmp)
            out_path = tmp_dir / 'out.webp'
            if watermark is None:
                result = subprocess.run(
                    ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-threads', '1',
                     '-f', 'image2pipe', '-c:v', 'mjpeg' if kind == 'image/jpeg' else 'png', '-i', 'pipe:0',
                     '-frames:v', '1', '-c:v', 'libwebp', '-quality', str(quality), '-threads', '1',
                     '-y', '-f', 'webp', str(out_path)],
                    input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
            else:
                in_path = tmp_dir / f'in.{_EXT_BY_MIME[kind]}'
                stamp_path = tmp_dir / 'stamp.png'
                in_path.write_bytes(data)
                stamp_path.write_bytes(stamp_bytes)
                img_dims = _image_dimensions(data, kind) or _probe_dimensions(in_path)
                stamp_dims = _image_dimensions(stamp_bytes, 'image/png') or _probe_dimensions(stamp_path)
                if not img_dims or not stamp_dims:
                    raise ValueError('无法识别图片或水印印章尺寸。')
                graph = _watermark_filter_complex(img_dims[0], img_dims[1], stamp_dims[0], stamp_dims[1], watermark)
                result = subprocess.run(
                    ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-threads', '1',
                     '-i', str(in_path), '-i', str(stamp_path),
                     '-filter_complex', graph, '-map', '[out]',
                     '-frames:v', '1', '-c:v', 'libwebp', '-quality', str(quality), '-threads', '1',
                     '-y', '-f', 'webp', str(out_path)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45, check=False)
            encoded = out_path.read_bytes() if result.returncode == 0 and out_path.is_file() else b''
    except (subprocess.TimeoutExpired, OSError):
        raise ValueError('图片处理或转 WebP 超时，请检查 FFmpeg 与图片文件。') from None
    if (result.returncode or sniff(encoded) != 'image/webp'
            or len(encoded) < 12 or struct.unpack('<I', encoded[4:8])[0] != len(encoded) - 8):
        raise ValueError('图片加水印或转换 WebP 失败，请检查图片是否完整。')
    return encoded


Checkpoint = Callable[[dict[str, JsonValue]], None]


@dataclass(frozen=True)
class MediaResult:
    status: Literal['succeeded', 'retry', 'failed', 'unknown', 'manual', 'absent', 'obsolete', 'fenced']
    receipt: Receipt | None = None
    reason: str | None = None

    @classmethod
    def success(cls, **data: JsonValue) -> MediaResult:
        return cls('succeeded', receipt=Receipt(data=data))
