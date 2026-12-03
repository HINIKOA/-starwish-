"""Cross-process append and idempotent recovery for the JSONL audit log."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .durable_files import sync_directory
from .file_mutex import file_mutex
from .snapshot_guard import soul_guard


def _append(path: Path, event: dict, operation_id: str | None = None) -> bool:
    record = dict(event)
    if operation_id is not None:
        record["operation_id"] = operation_id
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with soul_guard(), file_mutex(path.with_suffix(".lock")), path.open("a+b") as stream:
        found = False
        if operation_id is not None:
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
        if operation_id is not None:
            stream.flush()
            os.fsync(stream.fileno())
            sync_directory(path.parent)
    return not found


def append_event(path: Path, event: dict) -> None:
    _append(path, event)


def append_unique_event(path: Path, event: dict, operation_id: str) -> bool:
    if not operation_id:
        raise ValueError("A recovery event needs an operation ID.")
    return _append(path, event, operation_id)
