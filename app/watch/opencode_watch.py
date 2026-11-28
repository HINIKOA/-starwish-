"""OpenCode watch state: discovery, file signatures and cursor commits."""
from __future__ import annotations

import time
from pathlib import Path

from . import adapters, opencode
from .cursor_checkpoint import CursorCheckpoint
from .source_discovery import regular_stat
from .state import State
from .turns import Turn


class ReadFailed(Exception):
    """The source SQLite snapshot was not available."""


def _signature(path: Path) -> list:
    stat = regular_stat(path)
    signature = [stat.st_mtime, stat.st_size]
    try:
        wal = regular_stat(path.with_name(path.name + "-wal"))
    except OSError:
        return signature
    signature.extend((wal.st_mtime, wal.st_size))
    return signature


def _new_cursor(client: str, watch_cfg: dict, now: float) -> dict:
    start = now
    if watch_cfg.get("backfill_existing"):
        start -= float(watch_cfg.get("hot_days") or 3) * 86400
    return {"c": client, "since": int(start * 1000), "sess": {}, "sig": None, "p": False}


def poll(state: State, client: str, client_cfg: dict, watch_cfg: dict, now: float, enqueue) -> None:
    idle = float(watch_cfg.get("idle_sec") or 45)
    for path in adapters.roots(client, client_cfg):
        try:
            signature = _signature(path)
        except OSError:
            continue
        key = str(path)
        cursor = state.dbs.get(key)
        if cursor is None:
            cursor = state.dbs[key] = _new_cursor(client, watch_cfg, now)
            state.clients.setdefault(client, {"init": now})
            state.save()
        if signature != cursor.get("sig"):
            cursor["lc"] = now
            enqueue("db", key)
        elif _idle_pending(cursor, now, idle):
            enqueue("db", key, force=True)


def _idle_pending(cursor: dict, now: float, idle: float) -> bool:
    return (bool(cursor.get("p")) and now - float(cursor.get("lc") or 0) >= idle
            and now >= float(cursor.get("retry") or 0))


def tracked_keys(state: State, client: str, scope):
    for key, cursor in list(state.dbs.items()):
        if cursor.get("c") == client and scope.allows(key):
            yield key


def defer(cursor: dict) -> None:
    cursor.update(p=True, retry=time.time() + 60)


def _advance(cursor: dict, info: dict, batch_state: dict) -> None:
    cursor["f"] = batch_state.get("f", 0)
    if batch_state.get("stopped"):
        defer(cursor)
        return
    pending = info["pending_min"]
    cursor["since"] = pending - 1 if pending is not None else max(int(cursor.get("since") or 0), int(info["max_seen"]))
    cursor["p"] = pending is not None


def process(key: str, cursor: dict, idle: float, force: bool, *, process_turns, save) -> int:
    path = Path(key)
    try:
        # Keep the version observed before reading. Later writes must trigger another poll.
        signature = _signature(path)
        turns, info = opencode.read_new(path, cursor, idle, force)
    except Exception as exc:  # SQLite and malformed records both leave the cursor unchanged.
        raise ReadFailed(str(exc)) from exc

    checkpoint = CursorCheckpoint(cursor, save)

    def mark(turn: Turn) -> None:
        sessions = cursor.get("sess", {})
        end = max(int(sessions.get(turn.session_id) or 0), int(turn.end))
        cursor["sess"] = {**sessions, turn.session_id: end}
        checkpoint.save()

    batch_state = {"f": int(cursor.get("f") or 0)}

    def finalize() -> None:
        _advance(cursor, info, batch_state)
        cursor["sig"] = signature
        checkpoint.save()

    return process_turns(turns, batch_state, force=True, on_done=mark, on_finish=finalize)
