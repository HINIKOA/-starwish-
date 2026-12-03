"""Cooperative, cross-process access guard for soul restore operations."""
from contextlib import contextmanager
import os
import threading
import time

from . import config

_local = threading.local()


def _lock(file, exclusive):
    deadline = time.monotonic() + 30
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(file.fileno()))
        overlapped = OVERLAPPED()
        while not kernel.LockFileEx(handle, (2 if exclusive else 0) | 1, 0, 1, 0, ctypes.byref(overlapped)):
            error = ctypes.get_last_error()
            if error not in (33, 158):
                raise ctypes.WinError(error)
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for soul guard")
            time.sleep(0.05)
        return (kernel, handle, overlapped)
    import fcntl
    while True:
        try:
            fcntl.flock(file.fileno(), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for soul guard")
            time.sleep(0.05)
    return None


def _unlock(file, state):
    if os.name == "nt":
        import ctypes
        kernel, handle, overlapped = state
        if not kernel.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_UN)


@contextmanager
def soul_guard(exclusive=False):
    """Hold for the whole synchronous operation; lock upgrades are prohibited."""
    depth = getattr(_local, "depth", 0)
    if depth:
        if exclusive and not _local.exclusive:
            raise RuntimeError("cannot upgrade a shared soul guard")
        _local.depth += 1
        try:
            yield
        finally:
            _local.depth -= 1
        return
    config.SOUL_DIR.mkdir(parents=True, exist_ok=True)
    with open(config.SOUL_DIR / ".starwish-soul.lock", "a+b") as file:
        while True:
            state = _lock(file, exclusive)
            journal = config.SOUL_DIR / ".starwish-restore"
            if not journal.exists() or exclusive:
                break
            _unlock(file, state)
            state = _lock(file, True)
            try:
                _local.depth, _local.exclusive = 1, True
                from .sync import recover_restore
                recover_restore()
            finally:
                _local.depth = 0
                _unlock(file, state)
        _local.depth, _local.exclusive = 1, exclusive
        try:
            if exclusive and journal.exists():
                from .sync import recover_restore
                recover_restore()
            yield
        finally:
            _local.depth = 0
            _unlock(file, state)
