"""Cross-process append and idempotent recovery for the JSONL audit log."""
from __future__ import annotations

import json
import os
from itertools import islice
from pathlib import Path

from .durable_files import sync_directory
from .file_mutex import file_mutex
from .snapshot_guard import soul_guard


def _append(path: Path, event: dict, operation_id: str | None = None, *, check_existing: bool = True) -> bool:
    record = dict(event)
    if operation_id is not None:
        record["operation_id"] = operation_id
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with soul_guard(), file_mutex(path.with_suffix(".lock")), path.open("a+b") as stream:
        found = False
        if operation_id is not None and check_existing:
            stream.seek(0)
            for previous in stream:
                try:
                    parsed = json.loads(previous)
                except (ValueError, UnicodeError):
                    continue
                if (isinstance(parsed, dict) and parsed.get("operation_id") == operation_id
                        and parsed.get("type") == record.get("type")):
                    found = True
                    break
        end = stream.seek(0, os.SEEK_END)
        if end:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                # Keep a torn record isolated; valid later records must start on a new line.
                stream.write(b"\n")
        if not found:
            stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
        sync_directory(path.parent)
    return not found


def append_event(path: Path, event: dict) -> None:
    _append(path, event)


def append_fresh_event(path: Path, event: dict, operation_id: str) -> None:
    """Durable first delivery only. The caller must exclude concurrent recovery."""
    if not operation_id:
        raise ValueError("A recoverable event needs an operation ID.")
    _append(path, event, operation_id, check_existing=False)


def append_unique_event(path: Path, event: dict, operation_id: str) -> bool:
    if not operation_id:
        raise ValueError("A recovery event needs an operation ID.")
    return _append(path, event, operation_id)


def _tail_lines(stream, max_bytes: int):
    end = stream.seek(0, os.SEEK_END)
    lower = max(0, end - max_bytes)
    pending = []
    first = True
    while end > lower:
        start = max(lower, end - (64 << 10))
        stream.seek(start)
        pieces = stream.read(end - start).split(b"\n")
        pending.append(pieces.pop())
        if pieces:
            line = b"".join(reversed(pending))
            if line or not first:
                yield line
            first = False
            yield from reversed(pieces[1:])
            pending = [pieces[0]]
        end = start
    # A byte-limited slice can begin in the middle of a record.
    if lower == 0 and pending:
        yield b"".join(reversed(pending))


def read_tail_events(path: Path, limit: int, *, max_bytes: int = 8 << 20) -> list[dict]:
    """Read the newest physical records first, without loading older log pages."""
    if limit <= 0 or max_bytes <= 0:
        return []
    events = []
    try:
        with path.open("rb") as stream:
            for line in islice(_tail_lines(stream, max_bytes), limit):
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if isinstance(event, dict):
                    events.append(event)
    except FileNotFoundError:
        return []
    return events
