"""Hand off offline hook notifications without stealing concurrent appends."""
from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from ..snapshot_guard import soul_guard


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


@soul_guard()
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


def _decode(line: bytes) -> tuple[str, dict] | None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    client, payload = record.get("client"), record.get("payload")
    if isinstance(client, str) and client and (payload is None or isinstance(payload, dict)):
        return client, payload or {}
    return None


def _dispatch(batch: Path, retry: Path, notify) -> int:
    accepted = 0
    with batch.open("rb") as stream, retry.open("wb") as deferred:
        for line in stream:
            notice = _decode(line)
            if notice is None:
                continue
            try:
                result = notify(*notice, delay=0)
            except OSError:
                deferred.write(line if line.endswith(b"\n") else line + b"\n")
                continue
            if not isinstance(result, dict) or result.get("ok") is not False:
                accepted += 1
    return accepted


def _deliver(batch: Path, notify) -> int:
    with tempfile.TemporaryDirectory(prefix=".watch-replay-", dir=batch.parent) as temporary:
        retry = Path(temporary) / "retry.jsonl"
        count = _dispatch(batch, retry, notify)
        # Keep the original batch until its retry subset is ready to replace it.
        if retry.stat().st_size:
            retry.replace(batch)
        else:
            batch.unlink()
        return count


@soul_guard()
def replay(path: Path, notify) -> int:
    batch = path.with_suffix(".replaying.jsonl")
    if not (path.exists() or batch.exists()):
        return 0
    try:
        with _locked(path.with_suffix(".replay.lock"), wait=False) as acquired:
            if not acquired:
                return 0
            _claim(path, batch)
            return _deliver(batch, notify)
    except OSError:
        return 0
