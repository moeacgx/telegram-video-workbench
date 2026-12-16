"""Immutable content-addressed attachment files. The database stores only reference, size, type and SHA-256."""
from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path


class AttachmentError(ValueError):
    """The upload itself is unacceptable (client error)."""


class IntegrityError(RuntimeError):
    """A stored file is missing or no longer matches its checksum."""


def sniff(data: bytes) -> str | None:
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


@dataclass(frozen=True)
class Stored:
    sha256: str
    size: int
    media_type: str
    key: str


class AttachmentStore:
    def __init__(self, root: Path, max_bytes: int):
        self.root = Path(root)
        self.max_bytes = max_bytes

    def path(self, key: str) -> Path:
        root = self.root.resolve()
        target = (root / key).resolve()
        if root not in target.parents:
            raise IntegrityError('附件路径越界')
        return target

    def check(self, data: bytes, declared: str | None, claimed_sha: str | None) -> Stored:
        """Validate an upload without touching the disk, so a bad upload never depends on the database."""
        if not data:
            raise AttachmentError('附件为空')
        if len(data) > self.max_bytes:
            raise AttachmentError(f'附件超过 {self.max_bytes // (1024 * 1024)} MB 上限')
        kind = sniff(data)
        if kind is None:
            raise AttachmentError('只接受 JPG、PNG 或 WebP 图片')
        if declared and declared.split(';')[0].strip().lower() != kind:
            raise AttachmentError(f'声明类型 {declared} 与文件内容 {kind} 不符')
        sha = hashlib.sha256(data).hexdigest()
        if claimed_sha is not None and claimed_sha.strip().lower() != sha:
            raise AttachmentError('上传内容的 SHA-256 与客户端声明不一致，可能传输出错')
        return Stored(sha, len(data), kind, f'{sha[:2]}/{sha}')

    def write(self, stored: Stored, data: bytes) -> None:
        """Persist already-validated bytes. Never overwrites an existing file with different content."""
        key, sha = stored.key, stored.sha256
        target = self.path(key)
        if target.exists():
            self.verify(key, sha)  # same content already stored; never overwrite
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix='.incoming-')
        try:
            with os.fdopen(fd, 'wb') as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if target.exists():
                self.verify(key, sha)  # a concurrent writer finished first
            else:
                os.replace(tmp, target)
                tmp = ''
                os.chmod(target, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)

    def put(self, data: bytes, declared: str | None, claimed_sha: str | None) -> Stored:
        stored = self.check(data, declared, claimed_sha)
        self.write(stored, data)
        return stored

    def verify(self, key: str, sha: str) -> Path:
        target = self.path(key)
        if not target.is_file():
            raise IntegrityError(f'附件文件缺失：{key}')
        if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise IntegrityError(f'附件文件已被改动（校验值不符）：{key}')
        return target
