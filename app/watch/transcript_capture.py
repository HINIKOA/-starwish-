"""Apply a transcript source policy before either capture path reads a file."""
from __future__ import annotations

import time
from pathlib import Path

from . import transcript_file
from .codex_review_queue import CodexReviewQueue
from .transcript_file import FileSnapshot
from .watch_policy import WatchPolicy


class TranscriptCapture:
    def __init__(self, state, enqueue):
        self.state = state
        self.enqueue = enqueue
        self.reviews = CodexReviewQueue()

    def _file(self, key: str, policy: WatchPolicy) -> dict | None:
        cursor = self.state.files.get(key)
        if not cursor:
            return None
        client = cursor["c"]
        return cursor if policy.allows(client) and policy.source(client).allows(key) else None

    def _request_review(self, key: str, cursor: dict, snapshot: FileSnapshot, now: float) -> None:
        offset = int(cursor.get("o") or 0)
        review = cursor.setdefault("review", {"o": offset if offset <= snapshot.size else 0})
        if snapshot.review_due(review, now):
            self.enqueue("codex_review", key)

    def capture(self, key: str, policy: WatchPolicy, *, force: bool, hint: str, ready, process_turns) -> int:
        cursor = self._file(key, policy)
        if cursor is None:
            return 0
        path = Path(key)
        snapshot = FileSnapshot.try_stat(path)
        if snapshot is None:
            return 0
        now = time.time()
        codex = cursor["c"] == "codex"
        if codex:
            self._request_review(key, cursor, snapshot, now)
        if not ready():
            cursor.update(p=True, retry=now + 60)
            snapshot.record(cursor)
            if codex:
                self.state.save()
            return 0
        return transcript_file.consume(
            path, snapshot, cursor, force=force or time.time() - snapshot.mtime >= policy.idle, hint=hint,
            only_session=policy.only_session, process_turns=process_turns, save=self.state.save,
        )

    def review(self, key: str, cfg: dict, policy: WatchPolicy) -> None:
        cursor = self._file(key, policy)
        review = cursor.get("review") if cursor and cursor["c"] == "codex" else None
        if not review or time.time() < review.get("retry", 0):
            self.reviews.cancel(key, self.enqueue)
            return
        self.reviews.process(key, review, cfg, enqueue=self.enqueue, save=self.state.save,
                             only_session=policy.only_session)
