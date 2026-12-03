"""Track the native task boundary independently from message deduplication."""
from __future__ import annotations

from .codex_event_scope import native_id
from .turn_stream import Builder
from .turns import Turn


class NativeTask:
    def __init__(self, rollout_id: str | None):
        self.rollout_id = rollout_id
        self.turn_id = ""
        self.offset: int | None = None
        self.cwd = ""

    def start(self, builder: Builder, incoming: str, offset: int) -> None:
        if incoming and incoming == self.turn_id:
            return  # A mirrored start cannot replace the original resume boundary.
        if self.turn_id and incoming:
            self._close_unfinished(builder, offset)
        self.turn_id, self.offset, self.cwd = incoming, offset, ""

    def origin(self, turn_id: str, fallback: int) -> int:
        return self.offset if self.offset is not None and self.turn_id == turn_id else fallback

    def claim(self, turn: Turn, turn_id: str) -> None:
        if self.turn_id == turn_id and native_id(turn_id):
            turn.native_phase = "started"

    def context(self, builder: Builder, payload: dict, user_id: str) -> None:
        incoming = payload.get("turn_id")
        if self.turn_id and incoming not in (None, "", self.turn_id):
            return
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            return
        builder.meta["cwd"] = cwd
        self._bind_cwd(builder, incoming, user_id, cwd)

    def _bind_cwd(self, builder: Builder, incoming, user_id: str, cwd: str) -> None:
        if self.turn_id and incoming == self.turn_id:
            self.cwd = cwd
            if builder.cur and user_id == self.turn_id:
                builder.cur.cwd = cwd

    def complete(self, builder: Builder, incoming: str | None, user_id: str, end: int) -> None:
        turn = builder.cur
        if turn and user_id == self.turn_id == incoming and native_id(self.turn_id):
            turn.native_phase = "completed"
            if self.cwd and self.rollout_id == turn.session_id:
                turn.native_turn_id = self.turn_id
                turn.cwd = self.cwd
        builder.finish_turn(end)
        self._clear()

    def abort(self, builder: Builder, end: int) -> None:
        if builder.cur and builder.cur.native_phase == "started":
            builder.cur.native_phase = "aborted"
        self._close_unfinished(builder, end)
        self._clear()

    @staticmethod
    def _close_unfinished(builder: Builder, end: int) -> None:
        if builder.cur and builder.cur.delegated:
            builder.cur = None
        else:
            builder.finish_turn(end)

    def _clear(self) -> None:
        self.turn_id, self.offset, self.cwd = "", None, ""

    def safe_offset(self, fallback: int) -> int:
        return min(fallback, self.offset) if self.turn_id and self.offset is not None else fallback
