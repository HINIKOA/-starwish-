"""Decode Claude and Responses-style messages on the same turn stream."""
from __future__ import annotations

import re
from pathlib import Path

from .transcript_text import message_text
from .turn_stream import Builder, iter_lines
from .turns import Turn, tool_desc

_COMMAND = re.compile(r"^\s*<(local-command-|command-name|command-message|command-args|system-reminder|bash-|user-memory-input)")


def _remember_text(meta: dict, key: str, value) -> None:
    if isinstance(value, str) and value:
        meta[key] = value


def _parse(client: str, data: bytes, base: int, meta: dict, path: Path, decode, *, flat: bool) -> tuple[list[Turn], int]:
    meta.setdefault("session_id", path.stem)
    builder = Builder(client, meta)
    end = base
    for start, end, event in iter_lines(data, base):
        if isinstance(event, dict) and not event.get("isSidechain"):
            session = event.get("sessionId") or (event.get("session_id") if flat else None)
            _remember_text(meta, "session_id", session)
            _remember_text(meta, "cwd", event.get("cwd"))
            decode(builder, event, start, end)
        builder.touch(end)
    return builder.result(end)


def _user(builder: Builder, event: dict, content, start: int, end: int) -> None:
    if event.get("isMeta"):
        return
    if isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    ):
        return
    text = message_text(content)
    if text and not _COMMAND.match(text):
        builder.user(text, event.get("timestamp"), start, end)


def _message(event: dict) -> dict:
    value = event.get("message")
    return value if isinstance(value, dict) else {}


def _claude(builder: Builder, event: dict, start: int, end: int) -> None:
    role = event.get("type")
    content = _message(event).get("content")
    if role == "user":
        _user(builder, event, content, start, end)
    elif role == "assistant":
        _claude_reply(builder, content, end)


def _claude_reply(builder: Builder, content, end: int) -> None:
    if not isinstance(content, list):
        builder.assistant(message_text(content), end)
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            builder.assistant(message_text(block.get("text")), end)
        elif kind == "tool_use":
            builder.tool(tool_desc(block.get("name"), block.get("input")), end)


def _responses(builder: Builder, event: dict, start: int, end: int) -> None:
    kind = event.get("type")
    if kind in ("user", "assistant"):
        _claude(builder, event, start, end)
    elif kind == "function_call":
        builder.tool(tool_desc(event.get("name"), event.get("arguments")), end)
    elif kind == "message" or (kind is None and event.get("role")):
        message = _message(event)
        role = event.get("role") or message.get("role")
        content = event.get("content", message.get("content"))
        if role == "user":
            _user(builder, event, content, start, end)
        elif role == "assistant":
            builder.assistant(message_text(content), end)


def parse_claude(client: str, data: bytes, base: int, meta: dict, path: Path) -> tuple[list[Turn], int]:
    return _parse(client, data, base, meta, path, _claude, flat=False)


def parse_workbuddy(client: str, data: bytes, base: int, meta: dict, path: Path) -> tuple[list[Turn], int]:
    return _parse(client, data, base, meta, path, _responses, flat=True)
