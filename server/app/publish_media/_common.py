from __future__ import annotations

from dataclasses import dataclass
import subprocess
from typing import Callable, Literal

from pydantic import JsonValue

from ..publish_jobs import Receipt


class RemoteError(Exception):
    """远端客户端无法给出可验证的结果。异常消息不携带凭据。"""


def encode_webp(data: bytes, quality: int) -> bytes:
    result = subprocess.run(
        ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'image2pipe', '-i', 'pipe:0',
         '-frames:v', '1', '-c:v', 'libwebp', '-quality', str(quality), '-f', 'webp', 'pipe:1'],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
    if result.returncode != 0 or not result.stdout:
        raise ValueError('图片转换 WebP 失败。')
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
