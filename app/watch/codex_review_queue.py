"""Bounded, resumable Codex review reads. The watcher serializes access."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path

from ..db import log_event
from ..evolve import codex_review
from .adapters import CodexReviewReader
from .cursor_checkpoint import CursorCheckpoint
from .transcript_file import matches_session

CHUNK_BYTES = 512 * 1024
READER_LIMIT = 32
log = logging.getLogger("starwish.watch")


class CodexReviewQueue:
    def __init__(self):
        self.readers: OrderedDict[str, CodexReviewReader] = OrderedDict()
        self.waiting: OrderedDict[str, None] = OrderedDict()
        # None reserves a slot for a waiter; an offset pins an incomplete pass.
        self.targets: dict[str, int | None] = {}

    def _admit(self, key: str) -> bool:
        if key not in self.targets and len(self.targets) >= READER_LIMIT:
            self.waiting[key] = None
            return False
        if key not in self.readers and len(self.readers) >= READER_LIMIT:
            idle = next(k for k in self.readers if k not in self.targets)
            del self.readers[idle]
        self.waiting.pop(key, None)
        return True

    def _wake_waiter(self, enqueue) -> None:
        if self.waiting and len(self.targets) < READER_LIMIT:
            key, _ = self.waiting.popitem(last=False)
            self.targets[key] = None
            enqueue("codex_review", key)

    def cancel(self, key: str, enqueue) -> None:
        self.readers.pop(key, None)
        self.targets.pop(key, None)
        self.waiting.pop(key, None)
        self._wake_waiter(enqueue)

    def _read(self, key: str, review: dict, target: int | None):
        path = Path(key)
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            identity = [info.st_dev, info.st_ino]
            reader = self.readers.pop(key, None)
            previous_end = reader.offset if reader else 0
            if review.get("file_id", identity) != identity or max(
                review["o"], review.get("s", 0), previous_end
            ) > info.st_size:
                review["o"] = 0
                reader = target = None
            review["file_id"] = identity
            reader = reader or CodexReviewReader(path, review["o"])
            # Pin only to the EOF of this pass, not to a continuously growing file.
            target = info.st_size if target is None else min(target, info.st_size)
            stream.seek(reader.offset)
            data = stream.read(min(CHUNK_BYTES, target - reader.offset))
        return reader, data, info, target

    def _consume(self, key: str, review: dict, cfg: dict, target: int | None, only_session: str | None):
        candidate = review.copy()
        reader, data, info, target = self._read(key, candidate, target)
        turns, safe = reader.feed(data)
        if not matches_session(only_session, reader.decoder.meta, turns):
            # Retry only after the source changes; never commit the conflicting offset.
            review.update(s=info.st_size, m=info.st_mtime)
            review.pop("retry", None)
            return False, None, None
        schedule = self._ingest(turns, cfg)
        review["file_id"] = candidate["file_id"]
        review.update(o=safe, s=reader.offset, m=info.st_mtime)
        review.pop("retry", None)
        continuation = target if data and reader.offset < info.st_size else None
        return schedule, reader, continuation

    @staticmethod
    def _ingest(turns, cfg: dict) -> bool:
        interval = int((cfg.get("evolve") or {}).get("nudge_interval", 10))
        schedule = False
        for turn in turns:
            if turn.native_turn_id:
                count = codex_review.ingest(turn, cfg)
                schedule |= interval > 0 and count >= interval
        return schedule

    def _resume(self, key: str, offset: int, target: int, enqueue) -> None:
        if offset < target:
            self.targets[key] = target
        enqueue("codex_review", key)

    def process(self, key: str, review: dict, cfg: dict, *, enqueue, save, only_session: str | None) -> None:
        if not self._admit(key):
            return
        checkpoint = CursorCheckpoint(review, save)
        try:
            self._process_admitted(key, review, cfg, only_session, checkpoint, enqueue)
        finally:
            self._wake_waiter(enqueue)

    def _process_admitted(self, key, review, cfg, only_session, checkpoint, enqueue) -> None:
        target = self.targets.pop(key, None)
        schedule, reader, continuation = self._consume_or_defer(key, review, cfg, target, only_session)
        try:
            checkpoint.save()
        except Exception:
            # A rollback restores the durable cursor, but the next poll still needs a retry signal.
            review["retry"] = time.time() + 60
            raise
        if reader is not None:
            self.readers[key] = reader
            if continuation is not None:
                self._resume(key, reader.offset, continuation, enqueue)
        if schedule:
            codex_review.spawn(only_session=only_session)

    def _consume_or_defer(self, key, review, cfg, target, only_session):
        try:
            return self._consume(key, review, cfg, target, only_session)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.readers.pop(key, None)
            review["retry"] = time.time() + 60
            try:
                log_event("codex_review_ingest_error", error=type(exc).__name__)
            except OSError:
                log.warning("Could not save Codex review ingestion error")
            return False, None, None
