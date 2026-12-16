"""本地媒体占用与保留规则。候选计算只读取调用方提供的证据。"""
from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

GIB = 1024**3
ORIGINAL_CACHE_BYTES = 64 * GIB
PROXY_CACHE_BYTES = 2 * GIB
IDLE_SECONDS = 3600
RETENTION_SECONDS = 7 * 86400


def cache_quota(name: str, default: int) -> int:
    value = os.getenv(name) or str(default)
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or int(value) <= 0:
        raise ValueError(f'{name} 必须为正整数字节数。')
    return int(value)


@dataclass(frozen=True, slots=True)
class RetainedMedia:
    path: Path
    modified: float
    size: int


def reclamation_order(entries: Iterable[RetainedMedia], now: float, *, idle: int = IDLE_SECONDS) -> Iterator[RetainedMedia]:
    """生成空闲候选。调用方须在删除前持锁核对使用状态和恢复证据。"""
    yield from sorted((item for item in entries if now - item.modified >= idle),
                      key=lambda item: (item.modified, item.path))


def cache_files(root: Path):
    """盘点一级缓存目录的普通文件，包括不受回收管理的文件。"""
    for path in root.iterdir():
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            yield path, info


def try_cache_lock(path: Path, *, shared: bool = False) -> BinaryIO | None:
    # 固定槽文件不删除，以免不同进程分别锁住新旧文件。
    handle = path.open('a+b')
    try:
        if os.name == 'nt':
            _windows_lock(handle, shared)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return handle


def _windows_lock(handle: BinaryIO, shared: bool) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [('internal', ctypes.c_size_t), ('internal_high', ctypes.c_size_t),
                    ('offset', wintypes.DWORD), ('offset_high', wintypes.DWORD), ('event', wintypes.HANDLE)]

    lock = ctypes.WinDLL('kernel32', use_last_error=True).LockFileEx
    lock.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                     ctypes.POINTER(Overlapped))
    lock.restype = wintypes.BOOL
    flags = 1 if shared else 3  # 立即返回。共享读取锁允许同一代理并发服务多个 Range 请求。
    if not lock(msvcrt.get_osfhandle(handle.fileno()), flags, 0, 1, 0, ctypes.byref(Overlapped())):
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError(errno.EAGAIN, '媒体缓存正在使用。')
        raise ctypes.WinError(error)
