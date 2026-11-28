"""Read skill revisions from the append-only event log."""
from __future__ import annotations

import json
from collections import deque

from .. import config

SOURCE_TITLES = {"owner": "主人", "panel": "面板", "mcp": "MCP·AI", "review": "后台巡检", "api": "API", "import": "导入",
                 "rollback": "回滚", "approve": "批准待审", "command": "对话指令"}


def _events(name: str | None):
    try:
        events = config.EVENTS_PATH.open("r", encoding="utf-8")
    except FileNotFoundError:
        return
    with events:
        for line in events:
            if '"skill_change"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "skill_change" and (not name or event.get("name") == name):
                yield event


def _display(event: dict) -> dict:
    from ..core.history import diff_lines

    before = event.get("before") or {}
    after = event.get("after") or {}
    files = sorted(before.keys() | after.keys())
    source = event.get("source")
    return {**event, "source_title": SOURCE_TITLES.get(source, source),
            "diff": {key: diff_lines(before.get(key, ""), after.get(key, "")) for key in files
                     if before.get(key, "") != after.get(key, "")}}


def history(name: str | None = None, limit: int = 100) -> list[dict]:
    recent = deque(_events(name), maxlen=max(0, limit))
    return [_display(event) for event in reversed(recent)]


def find_revision(name: str, rev: int) -> dict | None:
    latest = None
    for event in _events(name):
        if event.get("rev") == rev:
            latest = event
    return latest
