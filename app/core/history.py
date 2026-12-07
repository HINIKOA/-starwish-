"""核心记忆 · 版本历史：完全来自只追加的事件日志 events.jsonl。

每次修改写一条 `core_change` 事件，带：
  rev（新版本号）、source（来源渠道）、actor、note、changed（改了哪些分区）、
  before / after（改动分区的前后内容）、snapshot（修改后三段完整内容）。
因此任意版本都能还原（回到此版本），任意一次修改都能撤销（回到修改前）。
旧版本（v1）留下的 `core_edit` 事件也会被读出来，按单分区处理。
"""
from __future__ import annotations

import copy
import difflib
import json
import os

from .. import config
from .store import SECTIONS, write_lock

CHANGE_TYPES = ("core_change", "core_edit", "core_lock")


def diff_lines(a: str, b: str) -> list[list[str]]:
    """逐行对比：返回 [["=", 行] | ["-", 行] | ["+", 行]]。"""
    al, bl = (a or "").splitlines(), (b or "").splitlines()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, al, bl, autojunk=False).get_opcodes():
        if op == "equal":
            out += [["=", x] for x in al[i1:i2]]
        else:
            out += [["-", x] for x in al[i1:i2]]
            out += [["+", x] for x in bl[j1:j2]]
    return out


def _parse_core_event(line: bytes) -> dict | None:
    if b'"core_' not in line:
        return None
    try:
        event = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return event if isinstance(event, dict) and event.get("type") in CHANGE_TYPES else None


class _HistoryIndex:
    """An in-process index; the JSONL remains the only source of truth."""

    def __init__(self):
        self.key = None
        self.fingerprint = None
        self.offset = 0
        self.anchor = b""
        self.events = []
        self.tail = None

    @staticmethod
    def _anchor(stream, offset):
        start = max(0, offset - 128)
        stream.seek(start)
        return stream.read(offset - start)

    def refresh(self, path):
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            self.__init__()
            return
        with stream:
            st = os.fstat(stream.fileno())
            key = (path.resolve(), st.st_dev, st.st_ino)
            fingerprint = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if key == self.key and fingerprint == self.fingerprint:
                return
            if (key != self.key or self.fingerprint is None or st.st_size <= self.fingerprint[0]
                    or self._anchor(stream, self.offset) != self.anchor):
                self.__init__()
            stream.seek(self.offset)
            self.tail = None
            remaining = st.st_size - self.offset
            while remaining > 0:
                line = stream.readline(remaining)
                if not line:
                    break
                event = _parse_core_event(line)
                if not line.endswith(b"\n"):
                    # Replay the unfinished tail on append instead of caching it twice.
                    self.tail = event
                    break
                remaining -= len(line)
                self.offset += len(line)
                if event is not None:
                    self.events.append(event)
            self.anchor = self._anchor(stream, self.offset)
            self.key, self.fingerprint = key, fingerprint


_index = _HistoryIndex()


def _iter_raw():
    _index.refresh(config.EVENTS_PATH)
    yield from _index.events
    if _index.tail is not None:
        yield _index.tail


def _normalize(e: dict, legacy_no: list[int]) -> dict:
    t = e.get("type")
    if t == "core_lock":
        return {"kind": "lock", "rev": e.get("rev"), "t": e.get("t"), "ts": e.get("ts"), "locked": e.get("locked"),
                "source": e.get("source", "panel"), "actor": e.get("actor", "owner"), "note": e.get("note", ""),
                "changed": [], "before": {}, "after": {}, "snapshot": None, "rollbackable": False}
    if t == "core_edit":  # v1 旧格式
        legacy_no[0] += 1
        sec = e.get("section")
        return {"kind": "edit", "rev": None, "legacy": True, "legacy_no": legacy_no[0], "t": e.get("t"), "ts": e.get("ts"),
                "source": "v1", "actor": e.get("actor", "owner"), "note": "", "changed": [sec] if sec else [],
                "before": {sec: e.get("old", "")}, "after": {sec: e.get("new", "")}, "snapshot": None, "rollbackable": True}
    return {"kind": e.get("kind", "edit"), "rev": e.get("rev"), "t": e.get("t"), "ts": e.get("ts"),
            "source": e.get("source", ""), "actor": e.get("actor", ""), "note": e.get("note", ""),
            "instruction": e.get("instruction", ""), "changed": e.get("changed", []),
            "before": e.get("before", {}), "after": e.get("after", {}), "snapshot": e.get("snapshot"),
            "rollbackable": True,
            **{k: e[k] for k in ("target_rev", "target_legacy") if k in e}}


@write_lock()
def all_entries() -> list[dict]:
    """时间正序的全部核心记忆历史。"""
    from .proposals import recover_pending_decisions

    recover_pending_decisions()
    n = [0]
    return [_normalize(copy.deepcopy(e), n) for e in _iter_raw()]


def list_history(limit: int = 100, with_diff: bool = True, include_lock: bool = True) -> list[dict]:
    items = all_entries()
    if not include_lock:
        items = [x for x in items if x["kind"] != "lock"]
    items = list(reversed(items))[: max(1, int(limit))]
    if with_diff:
        for x in items:
            x["diff"] = {s: diff_lines(x["before"].get(s, ""), x["after"].get(s, "")) for s in x["changed"]}
            x["changed_titles"] = [SECTIONS.get(s, s) for s in x["changed"]]
    return items


def find_entry(rev: int | None = None, legacy_no: int | None = None) -> dict | None:
    for x in all_entries():
        if rev is not None and x.get("rev") == rev and x["kind"] != "lock":
            return x
        if legacy_no is not None and x.get("legacy_no") == legacy_no:
            return x
    return None
