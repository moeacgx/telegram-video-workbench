from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import JsonValue

from ..publish_jobs import Receipt


class RemoteError(Exception):
    """远端客户端无法给出可验证的结果。异常消息不携带凭据。"""


Checkpoint = Callable[[dict[str, JsonValue]], None]


@dataclass(frozen=True)
class MediaResult:
    status: Literal['succeeded', 'retry', 'failed', 'unknown', 'manual', 'absent', 'obsolete', 'fenced']
    receipt: Receipt | None = None
    reason: str | None = None

    @classmethod
    def success(cls, **data: JsonValue) -> MediaResult:
        return cls('succeeded', receipt=Receipt(data=data))
