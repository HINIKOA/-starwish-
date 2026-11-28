"""Hand off offline hook notifications without stealing concurrent appends."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _locked(path: Path, *, wait: bool = True):
    with path.open("a+b") as handle:
        acquired = _acquire(handle, wait)
        yield acquired
    # Closing the handle releases either kind of lock.


def _acquire(handle, wait: bool) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(handle.fileno(), flags)
    except OSError:
        if wait:
            raise
        return False
    return True


def append(path: Path, client: str, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"client": client, "payload": payload, "t": time.time()}, ensure_ascii=False) + "\n"
    with _locked(path.with_suffix(".lock")), path.open("ab") as stream:
        stream.write(line.encode("utf-8"))


def _claim(path: Path, batch: Path) -> None:
    if batch.exists():
        return  # Resume a batch that was claimed before an interruption.
    with _locked(path.with_suffix(".lock")):
        path.replace(batch)


def _deliver(batch: Path, notify) -> int:
    count = 0
    with batch.open("rb") as stream:
        for line in stream:
            try:
                record = json.loads(line)
                notify(str(record.get("client") or ""), record.get("payload") or {}, delay=0)
            except Exception:
                continue  # Preserve line-level tolerance for old or malformed notices.
            count += 1
    return count


def replay(path: Path, notify) -> int:
    batch = path.with_suffix(".replaying.jsonl")
    if not (path.exists() or batch.exists()):
        return 0
    try:
        with _locked(path.with_suffix(".replay.lock"), wait=False) as acquired:
            if not acquired:
                return 0
            _claim(path, batch)
            count = _deliver(batch, notify)
            batch.unlink()
            return count
    except OSError:
        return 0
