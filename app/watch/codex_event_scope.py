"""Resolve Codex rollout identity and typed delegation bindings."""
from __future__ import annotations

import os
import re
from pathlib import Path

_NATIVE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_ROLLOUT = re.compile(r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl")
_DELEGATION = re.compile(
    rf"<codex_delegation>\r?\n  <source_thread_id>({_NATIVE_ID.pattern})</source_thread_id>\r?\n"
    r"  <input>(.*?)</input>\r?\n</codex_delegation>", re.DOTALL
)


def native_id(value) -> bool:
    return isinstance(value, str) and _NATIVE_ID.fullmatch(value) is not None


def rollout_label(path: Path) -> str:
    match = _ROLLOUT.fullmatch(path.name)
    return match[1] if match else path.stem


def codex_rollout_session(path: Path) -> str | None:
    match = _ROLLOUT.fullmatch(path.name)
    return match[1] if match and native_id(match[1]) else None


def event_turn_id(payload: dict, session: str, *, identified: bool, current: str) -> str | None:
    if identified or payload.get("type") == "item_completed":
        if payload.get("thread_id") not in (None, session):
            return None
    value = payload.get("turn_id")
    if value is None or value == "":
        return current
    return value if isinstance(value, str) else None


def session_metadata(payload: dict) -> dict[str, str]:
    metadata = {}
    for field in ("session_id", "id"):
        value = payload.get(field)
        if isinstance(value, str) and value:
            metadata["session_id"] = value
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        metadata["cwd"] = cwd
    return metadata


def delegation_binding() -> tuple[str, str] | None:
    source = os.environ.get("STARWISH_CODEX_DELEGATION_SOURCE", "")
    target = os.environ.get("STARWISH_CODEX_DELEGATION_TARGET", "")
    return (source, target) if native_id(source) and native_id(target) and source != target else None


def delegated_input(item: dict, source: str) -> str:
    # Trust only the typed Codex handoff event, not generic tool output.
    if (item.get("type"), item.get("namespace"), item.get("name")) != (
        "FunctionCallOutput", "codex_app", "send_message_to_thread"
    ):
        return ""
    output = item.get("output")
    match = _DELEGATION.fullmatch(output) if isinstance(output, str) else None
    return match[2] if match and match[1] == source else ""
