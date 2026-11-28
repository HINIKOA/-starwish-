"""Discovery and file selection shared by scheduled and manual capture."""
from __future__ import annotations

from . import adapters
from .transcript_file import FileSnapshot, new_cursor


class TranscriptScan:
    def __init__(self, state, enqueue):
        self.state = state
        self.enqueue = enqueue
        self.last_rescan: dict[str, float] = {}

    def _tracked(self, client: str, scope):
        for key, cursor in list(self.state.files.items()):
            if cursor.get("c") == client and scope.allows(key):
                yield key, cursor

    def track_notice(self, client: str, key: str, now: float) -> None:
        if key not in self.state.files:
            self.state.clients.setdefault(client, {"init": now})
            self.state.files[key] = new_cursor(client)
            self.state.save()

    def scan(self, client: str, ccfg: dict, watch: dict, now: float, scope) -> tuple[int, int]:
        self.last_rescan[client] = now
        hot_days = float(watch.get("hot_days") or 3)
        idle = float(watch.get("idle_sec") or 45)
        hot = hot_days * 86400
        initialized = client in self.state.clients
        backfill = bool(watch.get("backfill_existing"))
        new = 0
        for path, mtime, size in adapters.discover(client, ccfg, hot_days):
            if not scope.allows(path):
                continue
            key, snapshot = str(path), FileSnapshot(size, mtime)
            if self._recheck(key, snapshot, now, hot, idle):
                continue
            read_from_start = initialized or (backfill and now - mtime <= hot)
            self.state.files[key] = new_cursor(client, None if read_from_start else snapshot)
            new += 1
        self.state.clients.setdefault(client, {"init": now})
        total = sum(1 for _ in self._tracked(client, scope))
        if new or not initialized:
            self.state.save()
        return new, total

    def _recheck(self, key: str, snapshot: FileSnapshot, now: float, hot: float, idle: float) -> bool:
        cursor = self.state.files.get(key)
        if cursor is None:
            return False
        if _cold(cursor, now, hot):
            self._schedule(key, cursor, snapshot, now, idle)
        return True

    def poll(self, client: str, now: float, hot: float, idle: float, scope) -> None:
        for key, cursor in self._tracked(client, scope):
            if _cold(cursor, now, hot) and not cursor.get("p") and cursor.get("s", -1) >= 0:
                self._schedule_review(key, cursor, FileSnapshot(cursor["s"], cursor.get("m", 0)), now)
                continue
            snapshot = FileSnapshot.try_stat(key)
            if snapshot is not None:
                self._schedule(key, cursor, snapshot, now, idle)

    def pending(self, client: str, scope):
        for key, cursor in self._tracked(client, scope):
            snapshot = FileSnapshot.try_stat(key)
            if snapshot is not None and (snapshot.changed(cursor) or cursor.get("p")):
                yield key, snapshot.mtime

    def _schedule(self, key: str, cursor: dict, snapshot: FileSnapshot, now: float, idle: float) -> None:
        if snapshot.changed(cursor):
            self.enqueue("file", key)
        elif cursor.get("p") and now - snapshot.mtime >= idle and now >= float(cursor.get("retry") or 0):
            self.enqueue("file", key, force=True)
        self._schedule_review(key, cursor, snapshot, now)

    def _schedule_review(self, key: str, cursor: dict, snapshot: FileSnapshot, now: float) -> None:
        review = cursor.get("review")
        if cursor.get("c") == "codex" and review and snapshot.review_due(review, now):
            self.enqueue("codex_review", key)


def _cold(cursor: dict, now: float, hot: float) -> bool:
    return now - float(cursor.get("m") or 0) > hot
