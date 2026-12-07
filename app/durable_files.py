"""Durable publication helpers for recovery records and restored files."""
from __future__ import annotations

import os
import time
from pathlib import Path


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def durable_mkdir(path: Path) -> None:
    if path.is_dir():
        return
    durable_mkdir(path.parent)
    path.mkdir(exist_ok=True)
    sync_directory(path.parent)


def durable_replace(source: Path, target: Path) -> None:
    """Publish a same-volume, already-flushed file or a prepared directory."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        for delay in (0.02, 0.04, 0.08, 0.16, 0.32, 0):
            if move(str(source), str(target), 0x1 | 0x8):  # REPLACE_EXISTING | WRITE_THROUGH
                return
            error = ctypes.get_last_error()
            if error not in (5, 32, 33):
                raise ctypes.WinError(error)
            if not delay:
                raise ctypes.WinError(error, "文件仍被占用或无权限，请稍后重试")
            time.sleep(delay)
    else:
        os.replace(source, target)
        sync_directory(target.parent)
        if source.parent != target.parent:
            sync_directory(source.parent)
