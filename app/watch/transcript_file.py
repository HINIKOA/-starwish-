"""File snapshots and resumable transcript consumption."""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from . import adapters
from .cursor_checkpoint import CursorCheckpoint
from .dsh_transcript import read_dsh_bytes
from .source_discovery import regular_stat
from .turns import Turn

_READ_RETRY_SECONDS = 60


@dataclass(frozen=True)
class FileSnapshot:
    size: int
    mtime: float

    @classmethod
    def try_stat(cls, path: str | Path) -> FileSnapshot | None:
        try:
            stat = regular_stat(path)
        except OSError:
            return None
        return cls(stat.st_size, stat.st_mtime)

    def changed(self, cursor: dict) -> bool:
        return (self.size, self.mtime) != (cursor.get("s"), cursor.get("m"))

    def record(self, cursor: dict) -> None:
        cursor.update(s=self.size, m=self.mtime)

    def review_due(self, cursor: dict, now: float) -> bool:
        retry = cursor.get("retry", 0)
        return now >= retry and (bool(retry) or self.changed(cursor))

    def read(self, client: str, path: Path, offset: int) -> tuple[bytes, int] | None:
        if adapters.CLIENTS[client]["kind"] == "dsh":
            return _read_dsh(path, offset)
        base = offset if offset <= self.size else 0
        with path.open("rb") as stream:
            stream.seek(base)
            return stream.read(), base


def _read_dsh(path: Path, offset: int) -> tuple[bytes, int] | None:
    data = read_dsh_bytes(path)
    if data is None:
        return None
    base = offset if offset <= len(data) else 0
    return data[base:], base


def new_cursor(client: str, baseline: FileSnapshot | None = None) -> dict:
    cursor = {"c": client, "o": 0, "s": -1, "m": 0, "meta": {}, "p": False, "f": 0}
    if baseline is not None:
        cursor["o"] = baseline.size
        baseline.record(cursor)
    return cursor


def _read_turns(path: Path, chunk: tuple[bytes, int], offset: int, cursor: dict):
    data, base = chunk
    rewound = base != offset
    meta = {} if rewound else dict(cursor.get("meta") or {})
    turns, safe = adapters.parse(cursor["c"], data, base, meta, path)
    return turns, safe, meta, rewound


def _prepare_cursor(cursor: dict, meta: dict, *, rewind_to: int | None) -> None:
    if rewind_to is not None:
        cursor.update(o=rewind_to, f=0)
        cursor.pop("retry", None)
    cursor["meta"] = meta
    cursor.pop("read_retry", None)


def consume(path: Path, snapshot: FileSnapshot, cursor: dict, *, force: bool, hint: str,
            only_session: str | None, process_turns, save) -> int:
    offset = int(cursor.get("o") or 0)
    chunk = snapshot.read(cursor["c"], path, offset)
    checkpoint = CursorCheckpoint(cursor, save)
    if chunk is None:
        cursor["read_retry"] = time.time() + _READ_RETRY_SECONDS
        checkpoint.save()
        return 0
    turns, safe, meta, rewound = _read_turns(path, chunk, offset, cursor)
    if not matches_session(only_session, meta, turns):
        return 0
    _prepare_cursor(cursor, meta, rewind_to=chunk[1] if rewound else None)
    if force and turns:
        _add_hint(turns[-1], hint)

    def mark(turn: Turn) -> None:
        cursor["o"] = turn.end
        checkpoint.save()

    def finalize() -> None:
        snapshot.record(cursor)
        checkpoint.save()

    return process_turns(turns, cursor, force=force, end_safe=safe, on_done=mark, on_finish=finalize)


def matches_session(expected: str | None, meta: dict, turns: list[Turn]) -> bool:
    return expected is None or (meta.get("session_id") == expected and all(t.session_id == expected for t in turns))


def _add_hint(turn: Turn, hint: str) -> None:
    hint = hint.strip()
    if not turn.turn_complete and hint and hint[-40:] not in turn.assistant_text:
        turn.add_assistant(hint)
