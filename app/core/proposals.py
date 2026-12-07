"""核心记忆 · 提案：LLM 后台整理、导入、AI 自发的修改都只进入这里，等主人批准。"""
from __future__ import annotations

import copy
import json
import logging
import sqlite3
import time
import uuid
from contextlib import nullcontext
from datetime import datetime

from .. import config, star_audit
from ..db import get_conn, log_event
from ..events_io import append_fresh_event, append_unique_event
from ..snapshot_guard import soul_guard
from .edit import _merge
from .store import (SECTIONS, ConfirmRequiredError, CoreCorruptError, CoreEditPendingError, CoreLockedError, _load_core,
                    norm_section, render_md, sections_of, write_core, write_core_mirror, write_lock)


_DECISION_FIELDS = ("section", "mode", "content", "created_at")
log = logging.getLogger(__name__)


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


def _validate_direct_edit(before: dict, after: dict, events: list) -> None:
    old = sections_of(before)
    new = sections_of(after)
    if len(events) != 1:
        raise ValueError("expected one direct-edit event")
    event = events[0]
    changed = {key for key in old if old[key] != new[key]}
    if (after["rev"] != before["rev"] + 1 or before["locked"] != after["locked"]
            or not changed or set(event["changed"]) != changed or event["type"] != "core_change"
            or event["rev"] != after["rev"] or event["snapshot"] != new
            or event["before"] != {key: old[key] for key in changed}
            or event["after"] != {key: new[key] for key in changed}):
        raise ValueError("direct-edit snapshots and event disagree")


def _validate_direct_lock(before: dict, after: dict, events: list) -> None:
    if (len(events) != 1 or type(after["locked"]) is not bool or before["locked"] == after["locked"]
            or {**before, "locked": after["locked"]} != after
            or events[0]["type"] != "core_lock" or events[0]["locked"] != after["locked"]
            or events[0]["rev"] != after["rev"]):
        raise ValueError("core lock snapshots and event disagree")


_DIRECT_VALIDATORS = {"direct_edit": _validate_direct_edit, "direct_lock": _validate_direct_lock}


def _commit_direct_edit(before: dict, after: dict, event: dict, *, kind: str = "direct_edit") -> None:
    """Persist then deliver under the caller's uninterrupted core write lock."""
    operation = uuid.uuid4().hex
    event = dict(event, operation_id=operation)
    _DIRECT_VALIDATORS[kind](before, after, [event])
    intent = dict(kind=kind, before=before, after=after, events=[event])
    with get_conn() as c:
        _begin_durable_decision(c)
        _persist_intent(c, intent)
    try:
        result = recover_pending_decisions(_fresh_operation=operation)
        if result is None:
            raise CoreCorruptError("待恢复的直接核心修改记录不见了")
    except (OSError, sqlite3.Error, CoreCorruptError) as exc:
        log.warning("Core edit %s accepted; audit delivery pending (%s)", operation, type(exc).__name__)
        raise CoreEditPendingError(after["rev"], operation) from exc


def recover_pending_decisions(*, _fresh_operation: str | None = None) -> dict | None:
    """Finish a committed approval or direct edit under the core write lock."""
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
                validator = _DIRECT_VALIDATORS.get(intent.get("kind"))
                if validator is not None:
                    validator(before, after, events)
                elif "kind" not in intent:
                    _check_pending(c, intent)
                else:
                    raise ValueError("unknown core intent kind")
            except CoreCorruptError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise CoreCorruptError("待恢复核心变更记录无效，未覆盖核心记忆") from exc
        current = _load_core(require_existing=True)
        if current != before and current != after:
            raise CoreCorruptError("核心记忆与待恢复变更不一致，未覆盖核心记忆")
        if current != after:
            write_core(after)
        try:
            mirror = config.CORE_MD.read_text("utf-8")
        except (FileNotFoundError, UnicodeError):
            mirror = None
        if mirror != render_md(after):
            write_core_mirror(after)
        for event in events:
            operation = event["operation_id"]
            # Only the writer holding the lock since intent creation knows it is the first attempt.
            append = append_fresh_event if validator is not None and operation == _fresh_operation else append_unique_event
            append(config.EVENTS_PATH, event, operation)
        with get_conn() as c:
            _begin_durable_decision(c)
            if validator is not None:
                c.execute("DELETE FROM core_decision_intent WHERE id=1")
                return {"rev": after["rev"], "applied": True}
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
    durable = conn is None and emit is None
    operation = None
    event = None
    scope = star_audit.transaction() if durable else get_conn() if conn is None else nullcontext(conn)
    with scope as c:
        dup = c.execute(
            "SELECT id FROM proposals WHERE section=? AND content=? AND status='pending'", (sec, content)
        ).fetchone()
        if dup:
            p = get_proposal(dup["id"], c)
            if durable:
                operation = star_audit.pending_for(c, -dup["id"])
        else:
            cur = c.execute(
                "INSERT INTO proposals(section, mode, content, reason, source, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (sec, mode, content, reason or "", source or "", "pending", time.time()),
            )
            pid = cur.lastrowid
            p = get_proposal(pid, c)
            event = dict(id=pid, section=sec, mode=mode, content=content, reason=reason, source=source)
            if durable:
                operation = star_audit.record_event(c, "proposal_create", **event)
    if event is not None and not durable:
        (emit if emit is not None else log_event)("proposal_create", **event)
    return star_audit.finish(p, operation)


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
                operation = star_audit.record_event(c, "proposal_reject", id=pid)
            else:
                if not confirm:
                    raise ConfirmRequiredError("批准提案会修改核心记忆，需要 confirm=true")
                _persist_intent(c, _make_intent(pid, p, edited_content))
        if approve:
            result = recover_pending_decisions()
            if result is None:
                raise CoreCorruptError("已提交的提案恢复记录不见了")
            return result
        return star_audit.finish(result, operation)
