"""Decode native Codex rollout events for capture and incremental skill review."""
from __future__ import annotations

import hashlib
from pathlib import Path

from .codex_event_scope import (
    codex_rollout_session, delegated_input, delegation_binding, event_turn_id, rollout_label, session_metadata,
)
from .codex_native_task import NativeTask
from .transcript_text import message_text
from .turn_stream import Builder, complete_end, iter_lines
from .turns import Turn, clip, tool_desc

_TOOL_EVENTS = ("function_call", "custom_tool_call", "local_shell_call")


class CodexDecoder:
    def __init__(self, client: str, path: Path, meta: dict, *, review: bool = False):
        label = rollout_label(path)
        self.explicit_session = bool(meta.get("session_id") and meta["session_id"] != label)
        meta.setdefault("session_id", label)
        self.meta = meta
        self.rollout_id = codex_rollout_session(path)
        self.builder = Builder(client, meta)
        self.review = review
        self.task = NativeTask(self.rollout_id)
        self.user_id = ""
        self.inputs: set[str] = set()
        self.replies: set[str] = set()
        self.relay = delegation_binding()

    def _sample(self, text: str) -> str:
        return clip(text, 3000) if self.review else text

    def _key(self, text: str) -> str:
        if self.review:
            return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        return text

    def _user(self, text, ts, start, end, turn_id, *, delegated=False):
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            return
        key = self._key(text)
        current = self.builder.cur
        if current and turn_id and turn_id == self.user_id:
            if key not in self.inputs and not delegated:
                current.user_text = self._sample(current.user_text + "\n" + text)
                self.inputs.add(key)
            self.builder.touch(end)
            return
        self.builder.user(self._sample(text), ts, self.task.origin(turn_id, start), end)
        current = self.builder.cur
        self.user_id = turn_id
        self.inputs = {key}
        self.replies.clear()
        current.delegated = delegated
        self.task.claim(current, turn_id)

    def _reply(self, text, end):
        text = text.strip() if isinstance(text, str) else ""
        key = self._key(text)
        current = self.builder.cur
        if not (text and current and key not in self.replies):
            self.builder.touch(end)
            return
        self.builder.assistant(text, end)
        current.assistant_text = self._sample(current.assistant_text)
        self.replies.add(key)

    def _context(self, payload, end):
        session = self.rollout_id or self.meta["session_id"]
        if (self.rollout_id or self.explicit_session) and payload.get("thread_id") not in (None, session):
            return
        self.task.context(self.builder, payload, self.user_id)
        self.builder.touch(end)

    def _complete(self, payload, end):
        current = self.builder.cur
        if current and not current.assistant_text and payload.get("last_agent_message"):
            self._reply(payload["last_agent_message"], end)
        self.task.complete(self.builder, payload.get("turn_id"), self.user_id, end)

    def _relay_matches(self, payload, session_id):
        return (self.relay is not None and not self.builder.cur and self.task.turn_id
                and payload.get("turn_id") == self.task.turn_id and payload.get("thread_id") == session_id == self.relay[1]
                and self.task.offset is not None)

    def _item(self, payload, ts, start, end, turn_id):
        item = payload.get("item")
        if not isinstance(item, dict):
            self.builder.touch(end)
            return
        session_id = self.meta["session_id"]
        kind = item.get("type")
        if kind == "UserMessage":
            self._user(message_text(item.get("content")), ts, start, end, turn_id)
        elif kind == "AgentMessage" and item.get("phase") == "final_answer":
            self._reply(message_text(item.get("content")), end)
        elif self._relay_matches(payload, session_id):
            self._user(delegated_input(item, self.relay[0]), ts, self.task.offset, end, self.task.turn_id, delegated=True)
        else:
            self.builder.touch(end)

    def _event(self, payload, ts, start, end):
        turn_id = event_turn_id(payload, self.meta["session_id"],
                                identified=self.rollout_id is not None or self.explicit_session, current=self.task.turn_id)
        if turn_id is None:
            return
        kind = payload.get("type")
        if kind == "task_started":
            self.task.start(self.builder, payload.get("turn_id") or "", start)
            return
        if self.task.turn_id and turn_id != self.task.turn_id:
            return
        self._turn_event(kind, payload, ts, start, end, turn_id)

    def _turn_event(self, kind, payload, ts, start, end, turn_id):
        if kind == "user_message":
            self._user(payload.get("message"), ts, start, end, turn_id)
        elif kind == "agent_message":
            self._reply(payload.get("message"), end)
        elif kind == "item_completed":
            self._item(payload, ts, start, end, turn_id)
        elif kind in ("task_complete", "turn_complete"):
            self._complete(payload, end)
        elif kind == "turn_aborted":
            self.task.abort(self.builder, end)
        else:
            self.builder.touch(end)

    def _session_meta(self, payload, end):
        metadata = session_metadata(payload)
        self.explicit_session |= "session_id" in metadata
        self.meta.update(metadata)
        self.builder.touch(end)

    def consume(self, start: int, end: int, row) -> None:
        if not isinstance(row, dict):
            self.builder.touch(end)
            return
        kind, payload = row.get("type"), row.get("payload") or {}
        if not isinstance(payload, dict):
            self.builder.touch(end)
            return
        if kind == "event_msg":
            self._event(payload, row.get("timestamp"), start, end)
        elif kind == "turn_context":
            self._context(payload, end)
        elif kind == "session_meta":
            self._session_meta(payload, end)
        elif kind == "response_item" and not self.review and payload.get("type") in _TOOL_EVENTS:
            name = payload.get("name") or payload["type"]
            self.builder.tool(tool_desc(name, payload.get("arguments") or payload.get("input") or payload.get("action")), end)
        else:
            self.builder.touch(end)

    def result(self, consumed_to: int) -> tuple[list[Turn], int]:
        if self.review:
            turns = self.builder.turns[:]
            safe = self.builder.cur.start if self.builder.cur else consumed_to
        else:
            turns, safe = self.builder.result(consumed_to)
        self.builder.turns.clear()
        # Keep the task start even when the first user message has not arrived yet.
        return turns, self.task.safe_offset(safe)


def parse_codex(client: str, data: bytes, base: int, meta: dict, path: Path) -> tuple[list[Turn], int]:
    decoder = CodexDecoder(client, path, meta)
    for row in iter_lines(data, base):
        decoder.consume(*row)
    return decoder.result(complete_end(data, base))
