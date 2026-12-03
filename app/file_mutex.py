"""Cross-process advisory locks for read-modify-write operations."""
from __future__ import annotations

import errno
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_local = threading.local()


@contextmanager
def file_mutex(path: Path, timeout: float = 10):
    key = os.path.normcase(str(path.resolve()))
    held = getattr(_local, "held", None)
    if held is None:
        _local.held = held = set()
    if key in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            def acquire():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"File lock timed out: {path.name}") from exc
                time.sleep(0.025)
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)
