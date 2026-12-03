"""Shared JSONL framing and turn assembly for transcript adapters."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .turns import Turn


def decode_json_line(raw: bytes | bytearray):
    try:
        return json.loads(raw.strip().decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None


def iter_lines(data: bytes, base: int):
    """只给完整的行（以 \\n 结尾）；返回生成器，元素 (起点, 终点, 对象或 None)。"""
    pos = 0
    n = len(data)
    while pos < n:
        nl = data.find(b"\n", pos)
        if nl < 0:
            return
        yield base + pos, base + nl + 1, decode_json_line(data[pos:nl])
        pos = nl + 1


def complete_end(data: bytes, base: int) -> int:
    i = data.rfind(b"\n")
    return base + i + 1 if i >= 0 else base


def iso(ts) -> str:
    """各种时间戳 → ISO 8601（带时区）。"""
    if isinstance(ts, bool):
        return ""
    if isinstance(ts, (int, float)):
        try:
            v = ts / 1000 if ts > 1e11 else ts
            return datetime.fromtimestamp(v, timezone.utc).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return ""
    if not isinstance(ts, str):
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return ts


class Builder:
    """把事件流拼成轮次。事件：user / assistant / tool / end / meta。"""

    def __init__(self, client: str, meta: dict):
        self.client = client
        self.meta = meta
        self.turns: list[Turn] = []
        self.cur: Turn | None = None

    def user(self, text: str, ts, start: int, end: int):
        text = (text or "").strip()
        if not text:
            return
        if self.cur:
            self.cur.turn_complete = True
            self.turns.append(self.cur)
        self.cur = Turn(self.client, self.meta.get("session_id", ""), self.meta.get("cwd", ""), iso(ts), text,
                        start=start, end=end)

    def assistant(self, text: str, end: int):
        if self.cur:
            self.cur.add_assistant(text)
            self.cur.end = end

    def tool(self, desc: str, end: int):
        if self.cur:
            self.cur.add_tool(desc)
            self.cur.end = end

    def touch(self, end: int):
        if self.cur:
            self.cur.end = end

    def finish_turn(self, end: int):
        if self.cur:
            self.cur.end = end
            self.cur.turn_complete = True
            self.turns.append(self.cur)
            self.cur = None

    def result(self, consumed_to: int) -> tuple[list[Turn], int]:
        """返回 (轮次列表, 可以安全推进到的偏移)。最后一轮未完成时也放进列表（turn_complete=False）。"""
        out = list(self.turns)
        safe = consumed_to
        if self.cur:
            out.append(self.cur)
            safe = self.cur.start
        for t in out:
            t.session_id = t.session_id or self.meta.get("session_id", "")
            t.cwd = t.cwd or self.meta.get("cwd", "")
        return out, safe
