"""本地原片的文件身份、校验摘要和冻结证据。"""
from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path

_PROFILE = 'h264-aac-720p-v1'


class PreviewFailed(ValueError):
    pass


class OriginalDamaged(PreviewFailed):
    pass


class OriginalUnverified(PreviewFailed):
    pass


class OriginalEvidenceConflict(PreviewFailed):
    pass


def protect_reader(file):
    if os.name == 'posix':
        import fcntl
        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OriginalDamaged('原片正在清理，请刷新。') from None


def merge_original_identity(*evidence):
    identity = {}
    for item in evidence:
        for field in ('size', 'checksum', 'duration_ms'):
            if (value := item.get(field)) is None:
                continue
            valid = (isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                     if field == 'checksum' else type(value) is int and value > 0)
            if not valid or identity.setdefault(field, value) != value:
                raise OriginalEvidenceConflict('原片核验记录与冻结身份不一致，请核对记录后恢复。')
    return identity


def expected_original(verified, frozen):
    identity = merge_original_identity(verified or {}, frozen or {})
    if frozen is not None and 'checksum' not in identity:
        raise OriginalEvidenceConflict('已冻结原片缺少可核对的摘要，无法确认同一版本。')
    return identity


def _file_identity(info) -> tuple[int, int, int, int, int | None]:
    if not stat.S_ISREG(info.st_mode):
        raise OriginalEvidenceConflict('原片缓存候选包含链接或非常规文件，请核对缓存目录。')
    # Windows 的路径 stat 与句柄 fstat 可能为同一文件返回不同的 ctime。
    change_time = None if os.name == 'nt' else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change_time


@dataclass(frozen=True, slots=True)
class OriginalContent:
    path: Path
    identity: tuple[int, int, int, int, int | None]
    checksum: str | None

    @classmethod
    def from_path(cls, path: Path, verified: dict | None):
        identity = _file_identity(path.lstat())
        checksum = None
        if verified is not None:
            checksum = verified.get('checksum')
            if (verified.get('extension', path.suffix) != path.suffix or verified.get('size', identity[2]) != identity[2]
                    or not isinstance(checksum, str) or not re.fullmatch(r'[0-9a-f]{64}', checksum)):
                raise OriginalDamaged('原片缓存与核验记录不符，请先恢复原片。')
        return cls(path, identity, checksum)

    @property
    def size(self) -> int:
        return self.identity[2]

    def still_current(self) -> bool:
        try:
            return _file_identity(self.path.lstat()) == self.identity
        except (FileNotFoundError, OriginalEvidenceConflict):
            return False

    def check_reader(self, file):
        if _file_identity(os.fstat(file.fileno())) != self.identity:
            raise OriginalDamaged('原片缓存已变更，请重新检查原片。')

    def hash_reader(self, file) -> str:
        protect_reader(file)
        self.check_reader(file)
        file.seek(0)
        checksum = file_digest(file, 'sha256').hexdigest()
        self.check_reader(file)
        if self.checksum is not None and checksum != self.checksum:
            raise OriginalDamaged('原片内容与核验摘要不符，请先恢复原片。')
        if not self.still_current():
            raise OriginalDamaged('核验期间原片发生变化，请重试。')
        file.seek(0)
        return checksum

    def _read_checksum(self) -> str:
        with self.path.open('rb') as file:
            return self.hash_reader(file)

    def verify_checksum(self, *, reuse=False) -> str:
        # Linux 的 ctime 会记录同长度写入，即使后续恢复了 mtime。Windows 逐次核验完整文件。
        checksum = _cached_digest(self) if reuse and os.name != 'nt' else self._read_checksum()
        if not self.still_current():
            raise OriginalDamaged('原片缓存已变更，请重新检查原片。')
        return checksum

    def key(self, asset_id):
        version = sha256(repr((_PROFILE, self.path.suffix, self.identity, self.checksum)).encode()).hexdigest()
        return f'{asset_id}-{version}'


@lru_cache(maxsize=128)
def _cached_digest(original):
    return original._read_checksum()
