"""Apply a batch of capture turns and commit each source cursor individually."""

from __future__ import annotations

import logging
import time
from enum import Enum, auto

from . import codex_capture, extract
from .cursor_checkpoint import CursorCheckpoint
from .turn_report import TurnReport
from .turns import Turn, is_trivial

MAX_FAILS = 3
log = logging.getLogger("starwish.watch")


class Progress(Enum):
    ADVANCE = auto()
    PENDING = auto()
    RETRY = auto()


def _needs_completion(turn: Turn, phase: str, force: bool) -> bool:
    return not turn.turn_complete and (not force or turn.delegated or phase == "started")


def _native_phase(turn: Turn) -> str:
    if turn.client == "codex" and not turn.delegated and codex_capture.enabled():
        return turn.native_phase
    return ""


class TurnBatch:
    def __init__(self, cfg, watch_cfg, *, status, client_stats, save):
        self.cfg = cfg
        self.report = TurnReport(watch_cfg, status, client_stats)
        self.save = save
        self.min_chars = int(watch_cfg.get("min_turn_chars") or 12)

    def run(self, turns: list[Turn], cursor: dict | None, *, force, end_safe, on_done, on_finish=None) -> int:
        try:
            progress = self._apply(turns, cursor, force=force, end_safe=end_safe, on_done=on_done)
            if on_finish is not None:
                on_finish()
        except Exception:
            try:
                self.report.finish(interrupted=True)
            except Exception:
                log.warning("Could not finish interrupted watch task", exc_info=True)
            raise
        self.report.finish(retry=progress is Progress.RETRY)
        return self.report.done

    def _apply(self, turns, cursor, *, force, end_safe, on_done) -> Progress:
        if on_done is None and cursor is not None and "o" in cursor:
            checkpoint = CursorCheckpoint(cursor, self.save)

            def on_done(turn):
                cursor["o"] = turn.end
                checkpoint.save()

        if cursor is not None:
            cursor.pop("stopped", None)
        progress = Progress.ADVANCE
        for turn in turns:
            progress = self._process(turn, cursor, force=force)
            if progress is not Progress.ADVANCE:
                break
            if on_done is not None:
                on_done(turn)
        self._finish_cursor(cursor, progress, end_safe)
        return progress

    def _process(self, turn: Turn, cursor: dict | None, *, force: bool) -> Progress:
        phase = _native_phase(turn)
        if _needs_completion(turn, phase, force):
            return Progress.PENDING
        if phase in ("aborted", "started") or is_trivial(turn, self.min_chars):
            self.report.skipped()
            return Progress.ADVANCE
        self.report.begin(turn.client)
        try:
            result = self._capture(turn)
        except codex_capture.Busy:
            return Progress.RETRY
        except Exception as exc:  # noqa: BLE001
            self.report.failed(turn.client, exc)
            return self._failure_progress(cursor)
        self.report.captured(turn.client, result)
        if cursor is not None:
            cursor["f"] = 0
        return Progress.ADVANCE

    def _capture(self, turn: Turn) -> dict | None:
        key = codex_capture.ordinary_key(turn)
        if key:
            return codex_capture.normal(turn, self.cfg, key)
        return extract.process_turn(turn, self.cfg)

    @staticmethod
    def _failure_progress(cursor: dict | None) -> Progress:
        if cursor is None:
            return Progress.ADVANCE
        cursor["f"] = int(cursor.get("f") or 0) + 1
        if cursor["f"] < MAX_FAILS:
            return Progress.RETRY
        cursor["f"] = 0  # Preserve the existing skip-after-three-failures policy.
        return Progress.ADVANCE

    @staticmethod
    def _finish_cursor(cursor: dict | None, progress: Progress, end_safe: int | None) -> None:
        if cursor is None:
            return
        if progress is Progress.RETRY:
            cursor.update(p=True, retry=time.time() + 60, stopped=True)
        elif "o" in cursor:
            if progress is Progress.ADVANCE and end_safe is not None:
                cursor["o"] = max(int(cursor.get("o") or 0), int(end_safe))
            cursor["p"] = progress is Progress.PENDING
