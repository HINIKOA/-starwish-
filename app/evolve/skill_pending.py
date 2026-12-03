"""Persistent skill-approval queue with an exclusive cross-process writer."""
from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager

from ..snapshot_guard import soul_guard
from .skill_format import SkillError
from .skill_storage import file_lock

_CODEX = "review:codex"
_UNREADABLE = "技能待审队列不可读，已保留原文件；请恢复后重试"
_INVALID = "技能待审队列格式错误，已保留原文件；请恢复后重试"
_APPLYING = "applying"
_FAILED = "failed"


def _valid_record(record) -> bool:
    if not isinstance(record, dict) or not isinstance(record.get("op"), dict):
        return False
    op = record["op"]
    return record.get("status") in (None, _APPLYING, _FAILED) and all(isinstance(value, str) and value for value in (
        record.get("id"), record.get("source"), op.get("action"), op.get("name"),
    ))


def _record(op: dict, reason: str, scan, source: str, now: float, **fields) -> dict:
    return {"id": uuid.uuid4().hex[:8], "op": op, "reason": reason, "scan": scan,
            "source": source, "created_at": now, **fields}


def _unseen_operations(operations: list[dict], records: list[dict], workspace: str):
    seen = [item["op"] for item in records if item["source"] == _CODEX and item.get("workspace") == workspace]
    for op in operations:
        if op not in seen:
            seen.append(op)
            yield op


class PendingQueue:
    def __init__(self, path, lock, write):
        self.path = path
        self.lock = lock
        self.atomic_write = write

    @contextmanager
    def locked(self):
        with soul_guard(), self.lock, file_lock(self.path().with_suffix(".lock")):
            yield

    def read(self) -> list[dict]:
        try:
            with self.locked():
                return self._read_locked()
        except OSError as exc:
            raise SkillError(_UNREADABLE) from exc

    def _read_locked(self) -> list[dict]:
        path = self.path()
        try:
            items = json.loads(path.read_text("utf-8"))
        except FileNotFoundError as exc:
            if not os.path.lexists(path):
                return []
            raise SkillError(_UNREADABLE) from exc
        except (OSError, ValueError) as exc:
            raise SkillError(_UNREADABLE) from exc
        self._validate(items)
        return items

    @staticmethod
    def _validate(items) -> None:
        if not isinstance(items, list) or not all(map(_valid_record, items)):
            raise SkillError(_INVALID)
        if len({item["id"] for item in items}) != len(items):
            raise SkillError(_INVALID)

    def write(self, records: list[dict], *, before_replace=None) -> None:
        self._validate(records)
        self.atomic_write(self.path(), json.dumps(records, ensure_ascii=False, indent=1), before_replace=before_replace)

    def stage(self, op: dict, reason: str, scan, source: str) -> dict:
        with self.locked():
            record = _record(op, reason, scan, source, time.time())
            self.write(self._read_locked() + [record])
            return record

    def stage_codex(self, operations: list[dict], *, workspace: str, session_id: str, batch: str,
                    authorize, before_replace) -> list[dict]:
        if not operations:
            return []
        with self.locked():
            if not authorize():
                return []
            items = self._read_locked()
            if any(rec.get("review_batch") == batch for rec in items):
                return []
            now = time.time()
            new = [_record(op, "Codex 工作区巡检，需主人批准", None, _CODEX, now,
                           workspace=workspace, session_id=session_id, review_batch=batch)
                   for op in _unseen_operations(operations, items, workspace)]
            if new:
                self.write(items + new, before_replace=before_replace)
            return new

    def decide(self, pid: str, approve: bool, *, apply, audit) -> dict:
        with self.locked():
            items = self._read_locked()
            record = next((item for item in items if item["id"] == pid), None)
            if record is None:
                raise KeyError("待审项不存在")
            rest = [item for item in items if item is not record]
            event = {"id": pid, "name": record["op"]["name"]}
            if not approve:
                self.write(rest)
                audit("skill_pending_reject", **event)
                return {"success": True, "rejected": True}
            return self._approve(record, items, rest, apply, audit, event)

    def _approve(self, record, items, rest, apply, audit, event) -> dict:
        if record.get("status") == _APPLYING:
            return {"success": False, "message": "上次批准结果未确认，请先检查技能历史，避免重复应用"}
        # Persist intent before the side effect: a crash must not replay the edit.
        record["status"] = _APPLYING
        record.pop("last_error", None)
        self.write(items)
        try:
            result = apply(record)
        except OSError as exc:
            audit("skill_pending_uncertain", **event, error_type=type(exc).__name__)
            return {"success": False, "message": "批准过程被中断，请检查技能历史。待审项已保留，不能直接重试"}
        if result.get("success"):
            return self._complete(result, rest, audit, event)
        error = result.get("message") or "技能未能应用"
        record.update(status=_FAILED, last_error=error)
        self.write(items)
        audit("skill_pending_failed", **event)
        return {"success": False, "message": error}

    def _complete(self, result, rest, audit, event) -> dict:
        try:
            self.write(rest)
        except OSError:
            return {"success": False, "applied": True, "queue_confirmed": False,
                    "message": "技能已应用，但待审队列未确认更新。请先检查技能历史，不要直接重试。"}
        try:
            audit("skill_pending_approve", **event)
        except OSError:
            return {**result, "audit_confirmed": False,
                    "message": "技能已应用并移出待审，但批准审计未确认。请检查技能历史。"}
        return result
