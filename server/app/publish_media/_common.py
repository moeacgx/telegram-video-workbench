from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import JsonValue

from ..attachments import sniff
from ..publish_jobs import Receipt


class RemoteError(Exception):
    """远端客户端无法给出可验证的结果。异常消息不携带凭据。"""


def encode_webp(data: bytes, quality: int) -> bytes:
    kind = sniff(data)
    if kind == 'image/webp':
        return data
    if kind not in ('image/jpeg', 'image/png'):
        raise ValueError('图片格式无法转换。')
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-threads', '1',
             '-f', 'image2pipe', '-c:v', 'mjpeg' if kind == 'image/jpeg' else 'png', '-i', 'pipe:0',
             '-frames:v', '1', '-c:v', 'libwebp', '-quality', str(quality), '-threads', '1', '-f', 'webp', 'pipe:1'],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
    except (subprocess.TimeoutExpired, OSError):
        raise ValueError('图片转 WebP 超时或编码器不可用。') from None
    if result.returncode or sniff(result.stdout) != 'image/webp':
        raise ValueError('图片转换 WebP 失败，请检查图片是否完整。')
    return result.stdout


Checkpoint = Callable[[dict[str, JsonValue]], None]


@dataclass(frozen=True)
class MediaResult:
    status: Literal['succeeded', 'retry', 'failed', 'unknown', 'manual', 'absent', 'obsolete', 'fenced']
    receipt: Receipt | None = None
    reason: str | None = None

    @classmethod
    def success(cls, **data: JsonValue) -> MediaResult:
        return cls('succeeded', receipt=Receipt(data=data))
