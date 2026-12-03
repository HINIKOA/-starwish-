"""核心记忆 · 提案：LLM 后台整理、导入、AI 自发的修改都只进入这里，等主人批准。"""
from __future__ import annotations

import copy
import json
import time
import uuid
from contextlib import nullcontext
from datetime import datetime

from .. import config
from ..db import get_conn, log_event
from ..events_io import append_unique_event
from ..snapshot_guard import soul_guard
from .edit import _merge
from .store import (SECTIONS, ConfirmRequiredError, CoreCorruptError, CoreLockedError, _load_core,
                    norm_section, render_md, sections_of, write_core, write_core_mirror, write_lock)


_DECISION_FIELDS = ("section", "mode", "content", "created_at")


def _expected_proposal(proposal: dict) -> dict:
    return {name: proposal[name] for name in _DECISION_FIELDS}


def _check_pending(c, intent: dict) -> None:
    proposal = get_proposal(intent["pid"], c)
    if not proposal or proposal["status"] != "pending" or _expected_proposal(proposal) != intent["proposal"]:
        raise CoreCorruptError("待恢复提案状态冲突，未覆盖核心记忆")


def _persist_intent(c, intent: dict) -> None:
    c.execute("""CREATE TABLE IF NOT EXISTS core_decision_intent (
        id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL
    )""")
    c.execute("INSERT INTO core_decision_intent(id,payload) VALUES(1,?)",
              (json.dumps(intent, ensure_ascii=False),))


def _complete_decision(c, intent: dict) -> dict:
    _check_pending(c, intent)
    c.execute("UPDATE proposals SET status='approved', decided_at=? WHERE id=? AND status='pending'",
              (intent["decided_at"], intent["pid"]))
    c.execute("DELETE FROM core_decision_intent WHERE id=1")
    return get_proposal(intent["pid"], c)


def _begin_durable_decision(c) -> None:
    # WAL NORMAL can lose an acknowledged commit after power loss.
    c.execute("PRAGMA synchronous=FULL")
    c.execute("BEGIN IMMEDIATE")


def recover_pending_decisions() -> dict | None:
    """Finish a committed approval while excluding competing core edits and restores."""
    with write_lock():
        if not config.DB_PATH.is_file():
            return None
        with get_conn() as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_decision_intent'").fetchone():
                return None
            row = c.execute("SELECT payload FROM core_decision_intent WHERE id=1").fetchone()
            if not row:
                return None
            try:
                intent = json.loads(row[0])
                before, after, events = (intent[key] for key in ("before", "after", "events"))
                if not isinstance(before, dict) or not isinstance(after, dict) or not isinstance(events, list):
                    raise ValueError("invalid decision intent")
                if not events or any(not isinstance(event, dict) or not isinstance(event.get("operation_id"), str)
                                     or not event["operation_id"] for event in events):
                    raise ValueError("invalid decision audit")
                _check_pending(c, intent)
            except CoreCorruptError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise CoreCorruptError("待恢复提案记录无效，未覆盖核心记忆") from exc
        current = _load_core(require_existing=True)
        if current != before and current != after:
            raise CoreCorruptError("核心记忆与待恢复提案不一致，未覆盖核心记忆")
        if current != after:
            write_core(after)
        try:
            mirror = config.CORE_MD.read_text("utf-8")
        except (FileNotFoundError, UnicodeError):
            mirror = None
        if mirror != render_md(after):
            write_core_mirror(after)
        for event in events:
            append_unique_event(config.EVENTS_PATH, event, event["operation_id"])
        with get_conn() as c:
            _begin_durable_decision(c)
            return _complete_decision(c, intent)


def _make_intent(pid: int, proposal: dict, edited_content: str | None) -> dict:
    before = _load_core()
    if before.get("locked"):
        raise CoreLockedError("核心记忆已上锁，请先在面板「核心记忆」模块里解锁")
    after = copy.deepcopy(before)
    section = norm_section(proposal["section"])
    old = before["sections"][section]["content"]
    content = edited_content if edited_content is not None else proposal["content"]
    new = _merge(old, content, proposal["mode"])
    now = time.time()
    op = uuid.uuid4().hex
    timestamp = dict(t=now, ts=datetime.now().astimezone().isoformat(timespec="seconds"))
    events = []
    if new != old.strip() and new != old:
        after["sections"][section]["content"] = new
        after["rev"] = int(after.get("rev") or 0) + 1
        after["updated_at"] = now
        note = f"批准提案 #{pid}" + (f"：{proposal['reason']}" if proposal.get("reason") else "")
        events.append(dict(type="core_change", rev=after["rev"], kind="edit", source="proposal",
                           actor=f"proposal#{pid}", note=note, instruction="", changed=[section],
                           before={section: old}, after={section: new}, snapshot=sections_of(after),
                           operation_id=op + ":core", **timestamp))
    events.append(dict(type="proposal_approve", id=pid, operation_id=op + ":approve", **timestamp))
    return dict(pid=pid, proposal=_expected_proposal(proposal), before=before, after=after,
                events=events, decided_at=now)


# ---------------- 提案 ----------------

@soul_guard()
def create_proposal(section: str, content: str, reason: str = "", source: str = "", mode: str = "append",
                    *, conn=None, emit=None) -> dict:
    sec = norm_section(section)
    if mode not in ("append", "replace"):
        mode = "append"
    content = (content or "").strip()
    if not content:
        raise ValueError("提案内容为空")
    with (get_conn() if conn is None else nullcontext(conn)) as c:
        dup = c.execute(
            "SELECT id FROM proposals WHERE section=? AND content=? AND status='pending'", (sec, content)
        ).fetchone()
        if dup:
            return get_proposal(dup["id"], c)
        cur = c.execute(
            "INSERT INTO proposals(section, mode, content, reason, source, status, created_at) VALUES (?,?,?,?,?,?,?)",
            (sec, mode, content, reason or "", source or "", "pending", time.time()),
        )
        pid = cur.lastrowid
        p = get_proposal(pid, c)
    (emit if emit is not None else log_event)("proposal_create", id=pid, section=sec, mode=mode, content=content,
                                             reason=reason, source=source)
    return p


def get_proposal(pid: int, conn=None) -> dict | None:
    def _q(c):
        r = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["section_title"] = SECTIONS.get(d["section"], d["section"])
        return d

    if conn is not None:
        return _q(conn)
    with write_lock():
        recover_pending_decisions()
        with get_conn() as c:
            return _q(c)


def list_proposals(status: str | None = "pending") -> list[dict]:
    with write_lock():
        recover_pending_decisions()
        with get_conn() as c:
            if status:
                rows = c.execute("SELECT * FROM proposals WHERE status=? ORDER BY id DESC", (status,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT 500").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["section_title"] = SECTIONS.get(d["section"], d["section"])
        out.append(d)
    return out


def decide_proposal(pid: int, approve: bool, confirm: bool, edited_content: str | None = None) -> dict:
    with write_lock():
        recover_pending_decisions()
        with get_conn() as c:
            _begin_durable_decision(c)
            p = get_proposal(pid, c)
            if not p:
                raise KeyError("提案不存在")
            if p["status"] != "pending":
                raise ValueError("该提案已处理")
            if not approve:
                c.execute("UPDATE proposals SET status='rejected', decided_at=? WHERE id=?", (time.time(), pid))
                result = get_proposal(pid, c)
            else:
                if not confirm:
                    raise ConfirmRequiredError("批准提案会修改核心记忆，需要 confirm=true")
                _persist_intent(c, _make_intent(pid, p, edited_content))
        if approve:
            result = recover_pending_decisions()
            if result is None:
                raise CoreCorruptError("已提交的提案恢复记录不见了")
            return result
        log_event("proposal_reject", id=pid)
        return result
