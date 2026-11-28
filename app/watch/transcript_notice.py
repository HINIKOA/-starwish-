"""Resolve transcript hook hints without enqueueing or modifying watch state."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import adapters
from .turns import Turn


@dataclass(frozen=True)
class TranscriptNotice:
    session_id: str
    hint: str
    raw: dict

    @classmethod
    def from_payload(cls, payload: dict) -> TranscriptNotice:
        sid = payload.get("session_id") or payload.get("thread-id") or payload.get("thread_id") or ""
        hint = payload.get("last_assistant_message") or payload.get("last-assistant-message") or ""
        return cls(str(sid), str(hint), payload)

    def find_file(self, client: str, client_cfg: dict, hot_days: float, scope) -> Path | None:
        raw_path = self.raw.get("transcript_path")
        if raw_path:
            candidate = Path(os.path.expandvars(str(raw_path))).expanduser()
            if scope.allows(candidate) and candidate.is_file():
                return candidate
        if not self.session_id:
            return None
        return adapters.find_session_file(client, client_cfg, self.session_id, hot_days, allows=scope.allows)

    def fallback_turn(self, client: str) -> Turn | None:
        messages = self.raw.get("input-messages") or self.raw.get("input_messages")
        prompt = ("\n".join(messages) if isinstance(messages, list) and all(isinstance(x, str) for x in messages)
                  else str(self.raw.get("prompt") or ""))
        if not self.hint or not prompt:
            return None
        cwd = str(self.raw.get("cwd") or "")
        return Turn(client, self.session_id, cwd, "", prompt, self.hint, turn_complete=True)
