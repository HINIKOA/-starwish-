"""技能库：AI 的「程序性记忆」（怎么做某件事），与星星（发生过什么）和核心记忆（我是谁）并列。

格式兼容 Hermes Agent / agentskills.io：
    soul/skills/[分类/]<名字>/SKILL.md      YAML 头（name、description 必填）+ Markdown 正文
                                  references/ templates/ scripts/ assets/   辅助文件
操作：create / patch（模糊匹配热补丁）/ edit（整篇重写）/ archive（归档=变暗，不硬删）/ restore /
      write_file / remove_file / rollback（回到任意版本）
内容写入：预检安全扫描 → 原子写入 → 记 `skill_change` 事件（前/后全文）及使用统计。
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from .. import config
from ..db import log_event
from ..snapshot_guard import soul_guard
from . import guard
from .skill_catalog import SkillCatalog
from .skill_change_policy import ARCHIVE_ACTIONS, admit
from .skill_edits import FileEdit, PatchMismatch, safe_target
from .skill_format import SkillError, make_skill_md as make_skill_md, normalize_newlines, validate_content, validate_name
from .skill_history import find_revision, history as history
from .skill_pending import PendingQueue
from .skill_snapshots import RestorePlan, SkillMoveConflict, move_skill, skill_move_target, snapshot as _snapshot
from .skill_storage import atomic_write
from .skill_usage import UsageStore

LOCK = threading.RLock()

def skills_dir() -> Path:
    d = config.SOUL_DIR / "skills"
    d.mkdir(parents=True, exist_ok=True)
    return d


def archive_dir() -> Path:
    d = skills_dir() / ".archive"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _usage_path() -> Path:
    return skills_dir() / ".usage.json"


def _pending_path() -> Path:
    return skills_dir() / ".pending.json"


# ---------------- 工具函数 ----------------



# ---------------- 查找 ----------------



def _is_archived(d: Path) -> bool:
    return d.is_relative_to(archive_dir())


# ---------------- 使用统计 & 亮度 ----------------

_usage_store = UsageStore(_usage_path, LOCK)
_usage = _usage_store.read
set_usage = _usage_store.set
bump = _usage_store.bump
_catalog = SkillCatalog(skills_dir, archive_dir, _usage)
find = soul_guard()(_catalog.find)
list_skills = soul_guard()(_catalog.list)
relevant = soul_guard()(_catalog.relevant)
scoped_contents = soul_guard()(_catalog.scoped_contents)
active_content = soul_guard()(_catalog.active_content)


# ---------------- 读 ----------------

@soul_guard()
def view(name: str, bump_view: bool = True) -> dict:
    info = _catalog.view(name)
    if bump_view and not info["archived"]:
        bump(info["name"], "views")
    return info


@soul_guard()
def read_file(name: str, file_path: str) -> str:
    d = find(name, include_archived=True)
    if not d:
        raise KeyError(f"技能 {name} 不存在")
    t = safe_target(d, file_path)
    if not t.exists():
        raise KeyError(f"文件 {file_path} 不存在")
    return t.read_text("utf-8", errors="replace")


# ---------------- 相关度（给注入用） ----------------



# ---------------- 待审（主人批准） ----------------

_pending = PendingQueue(_pending_path, LOCK, atomic_write)
list_pending = _pending.read
_pending_lock = _pending.locked


def _stage(op: dict, reason: str, scan: dict | None, source: str) -> dict:
    rec = _pending.stage(op, reason, scan, source)
    _audit_stage(rec, reason=reason)
    return rec


def _audit_stage(record: dict, **details) -> None:
    op = record["op"]
    log_event("skill_staged", id=record["id"], action=op.get("action"), name=op.get("name"),
              source=record["source"], **details)


@soul_guard()
def stage_codex_review(operations: list[dict], *, workspace: str, session_id: str, batch: str, authorize,
                       before_replace=None) -> int:
    new = _pending.stage_codex(operations, workspace=workspace, session_id=session_id, batch=batch,
                               authorize=authorize, before_replace=before_replace)
    for record in new:
        _audit_stage(record, review_batch=batch)
    return len(new)


def decide_pending(pid: str, approve: bool) -> dict:
    return _pending.decide(pid, approve, apply=_apply_pending, audit=log_event)


def _apply_pending(record: dict) -> dict:
    source = record["source"]
    op = record["op"]
    if source == "review:codex":
        from .codex_review import approval_allowed

        if not approval_allowed(record):
            return {"success": False, "message": "该巡检的工作区授权或技能归属已变更"}
        field = "content" if op["action"] == "create" else "new_string"
        op = {**op, field: normalize_newlines(op[field])}
    return manage(**op, source="approve", trust="owner",
                  note=f"批准待审 {record['id']}（来自 {source}）", _bypass_gate=True)


# ---------------- 写 ----------------



def _log(action: str, name: str, before: dict, after: dict, source: str, note: str = "", **extra) -> int:
    rev = _usage_store.reserve_revision(name)
    log_event("skill_change", action=action, name=name, rev=rev, source=source, note=note or "",
              before=before, after=after, **extra)
    return rev


def _protected_skill(name: str) -> bool:
    directory = find(name)
    if directory is None:
        return False
    # Usage is keyed by basename, so it cannot prove ownership of a qualified alias.
    return directory.name != name or _usage().get(directory.name, {}).get("created_by") != "agent"


def _admit_or_stage(op: dict, cfg: dict, ctx: ChangeContext) -> dict | None:
    policy = admit(cfg, op["action"], owner=ctx.trust == "owner" or ctx.bypass_gate,
                   owner_skill=lambda: _protected_skill(op["name"]))
    if policy.denied:
        return {"success": False, "message": policy.denied}
    if policy.approval:
        rec = _stage(op, policy.approval, None, ctx.source)
        return {"success": True, "staged": True, "pending_id": rec["id"],
                "message": f"已提交主人批准（待审 {rec['id']}）：{policy.approval}"}
    return None


@soul_guard()
def manage(action: str, name: str, content: str | None = None, category: str | None = None,
           old_string: str | None = None, new_string: str | None = None, replace_all: bool = False,
           file_path: str | None = None, file_content: str | None = None, source: str = "owner",
           trust: str = "owner", note: str = "", _bypass_gate: bool = False, **_ignored) -> dict:
    """统一入口（对应 Hermes 的 skill_manage）。trust: owner / agent-created / imported。
    返回 {"success": bool, "message": ..., ...}；AI 写入被拦下时返回 {"staged": True, "pending_id": ...}。"""
    cfg = config.load_config().get("evolve", {})
    op = {"action": action, "name": name, "content": content, "category": category, "old_string": old_string,
          "new_string": new_string, "replace_all": replace_all, "file_path": file_path, "file_content": file_content}
    op = {k: v for k, v in op.items() if v not in (None, False)}
    ctx = ChangeContext(source, trust, note, _bypass_gate)
    with LOCK:
        pending = _admit_or_stage(op, cfg, ctx)
        if pending is not None:
            return pending
        try:
            return _manage(op, ctx)
        except PatchMismatch as e:
            return {"success": False, "message": str(e), "file_preview": e.preview}
        except SkillError as e:
            return {"success": False, "message": str(e)}


@dataclass(frozen=True)
class ChangeContext:
    source: str
    trust: str
    note: str
    bypass_gate: bool


def _write_if_allowed(d: Path, before: dict, edit: FileEdit, op: dict, ctx: ChangeContext) -> tuple[dict | None, str]:
    # Match the newline normalization of the file snapshot without exposing an unapproved edit.
    relative = (edit.target.parent.resolve().relative_to(d.resolve()) / edit.target.name).as_posix()
    candidate = before | {relative: normalize_newlines(edit.text)}
    scan = guard.scan_files(dict(sorted(candidate.items())))
    decision = "allow" if ctx.bypass_gate else guard.decide(scan, ctx.trust)
    verdict = scan["verdict"]
    if decision == "allow":
        atomic_write(edit.target, edit.text)
        return None, verdict
    if decision == "ask":
        rec = _stage(op, "安全扫描发现危险内容，需主人确认", scan, ctx.source)
        return {"success": True, "staged": True, "pending_id": rec["id"], "scan": scan,
                "message": f"安全扫描判定为 dangerous，已转主人批准（待审 {rec['id']}）\n" + guard.report(scan)}, verdict
    return {"success": False, "scan": scan, "message": "安全扫描未通过，未写入\n" + guard.report(scan)}, verdict


def _create(op: dict, ctx: ChangeContext) -> dict:
    name, category = op["name"], op.get("category")
    validate_name(name)
    if category:
        validate_name(category)
    if find(name, include_archived=True):
        raise SkillError(f"技能 {name} 已存在（归档的也算），请用 patch 修改或换个名字")
    content = op.get("content") or ""
    fm = validate_content(content)
    if str(fm.get("name")) != name:
        content = re.sub(r"(?m)^name:\s*.*$", f"name: {name}", content, count=1)
    d = skills_dir() / (category or "") / name
    edit = FileEdit(d / "SKILL.md", content, "SKILL.md")
    blocked, verdict = _write_if_allowed(d, _snapshot(d), edit, op, ctx)
    if blocked is not None:
        return blocked
    set_usage(name, created_at=time.time(), created_by="agent" if ctx.trust == "agent-created" else ctx.trust)
    rev = _log("create", name, {}, _snapshot(d), ctx.source, ctx.note, scan=verdict)
    return {"success": True, "message": f"已创建技能 {name}（r{rev}）", "rev": rev, "scan": verdict}


def _edit(d: Path, before: dict, op: dict, ctx: ChangeContext) -> dict:
    action, name = op["action"], op["name"]
    edit = FileEdit.write(d, op) if action == "write_file" else FileEdit.patch(d, op)
    blocked, verdict = _write_if_allowed(d, before, edit, op, ctx)
    if blocked is not None:
        return blocked
    after = _snapshot(d)
    if action == "write_file":
        rev = _log(action, name, before, after, ctx.source, ctx.note, file=edit.label)
        return {"success": True, "message": f"已写入 {name}/{edit.label}（r{rev}）", "rev": rev}
    bump(name, "patches")
    rev = _log(action, name, before, after, ctx.source, ctx.note, strategy=edit.strategy, scan=verdict)
    return {"success": True, "message": f"已修补 {name} 的 {edit.label}（{edit.count} 处，匹配策略 {edit.strategy}，r{rev}）",
            "rev": rev, "strategy": edit.strategy}


def _move_lifecycle(d: Path, name: str, *, archive: bool, ctx: ChangeContext) -> dict:
    if archive == _is_archived(d):
        return {"success": True, "message": f"技能 {name} 未归档"}
    live, archived = skills_dir(), archive_dir()
    source, destination = (live, archived) if archive else (archived, live)
    before = _snapshot(d)
    move_skill(d, source, destination)
    if archive:
        rev = _log("archive", name, before, before, ctx.source, ctx.note, archived=True)
        return {"success": True, "message": f"已归档技能 {name}（可在面板恢复，r{rev}）", "rev": rev}
    rev = _log("restore", name, before, before, ctx.source, ctx.note)
    return {"success": True, "message": f"已恢复技能 {name}（r{rev}）", "rev": rev}


def _remove_auxiliary(d: Path, name: str, file_path: str | None, ctx: ChangeContext) -> dict:
    target = safe_target(d, file_path)
    if target.name == "SKILL.md":
        raise SkillError("不能删除 SKILL.md；不要这个技能请用 archive")
    if not target.is_file():
        raise SkillError(f"文件 {file_path} 不存在或不是普通文件")
    before = _snapshot(d)
    target.unlink()
    rev = _log("remove_file", name, before, _snapshot(d), ctx.source, ctx.note, file=file_path)
    return {"success": True, "message": f"已删除 {name}/{file_path}（r{rev}）", "rev": rev}


def _manage(op: dict, ctx: ChangeContext) -> dict:
    action, name = op["action"], op["name"]
    if action == "create":
        return _create(op, ctx)
    d = find(name, include_archived=action == "restore")
    if not d:
        raise SkillError(f"技能 {name} 不存在（先用 skills_list 看看有哪些）")
    if _is_archived(d) and action != "restore":
        raise SkillError(f"技能 {name} 已归档，先 restore")
    if action in ("patch", "edit", "write_file"):
        return _edit(d, _snapshot(d), op, ctx)
    if action == "remove_file":
        return _remove_auxiliary(d, name, op.get("file_path"), ctx)
    if action == "restore" or action in ARCHIVE_ACTIONS:
        return _move_lifecycle(d, name, archive=action in ARCHIVE_ACTIONS, ctx=ctx)

    raise SkillError(f"未知操作 {action}（create / patch / edit / write_file / remove_file / archive / restore）")


# ---------------- 历史 / 回滚 ----------------



def _archive_activation(directory: Path):
    archived, live = archive_dir(), skills_dir()
    if not directory.is_relative_to(archived):
        return None
    skill_move_target(directory, archived, live)
    return partial(move_skill, directory, archived, live)


def _record_rollback(name, rev, label, source, before, published, restored) -> dict:
    try:
        if restored:
            _log("restore", name, before, before, "rollback", "")
        revision = _log("rollback", name, before, _snapshot(published), source, f"{label} r{rev}", target_rev=rev)
    except OSError:
        return {"success": False, "applied": True, "history_confirmed": False,
                "message": "技能内容已回滚，但历史记录未确认。请先检查当前内容和历史，不要直接重试。"}
    return {"success": True, "message": f"已{label} r{rev}，生成 r{revision}", "rev": revision}


def _undo_creation(directory: Path | None, name: str, rev: int) -> dict:
    if directory is None or _is_archived(directory):
        return {"success": True, "message": "无需处理"}
    return manage("archive", name, source="rollback", note=f"撤销 r{rev}（创建）")


def _rollback_directory(directory: Path | None, name: str) -> Path:
    if directory is not None:
        return directory
    validate_name(name)
    return skills_dir() / name


def _restore_revision(name: str, rev: int, mode: str, source: str, directory: Path, target) -> dict:
    plan = RestorePlan.prepare(directory, target)
    try:
        activate = _archive_activation(directory)
        published = plan.apply(atomic_write, finish=activate)
    except SkillMoveConflict as exc:
        return {"success": False, "message": str(exc)}
    label = "撤销" if mode == "undo" else "回到"
    return _record_rollback(name, rev, label, source, plan.before, published, activate is not None)


@soul_guard()
def rollback(name: str, rev: int, mode: str = "to", source: str = "panel") -> dict:
    """mode=to：回到第 rev 版之后的样子；mode=undo：撤销第 rev 版这次修改。"""
    if mode not in ("to", "undo"):
        raise SkillError("技能回滚模式只能是 to 或 undo")
    ev = find_revision(name, rev)
    if not ev:
        raise KeyError(f"找不到 {name} 的 r{rev}")
    target = ev["before"] if mode == "undo" else ev["after"]
    with LOCK:
        existing = find(name, include_archived=True)
        if target == {} and mode == "undo" and ev.get("action") == "create":
            return _undo_creation(existing, name, rev)
        directory = _rollback_directory(existing, name)
        return _restore_revision(name, rev, mode, source, directory, target)


@soul_guard()
def feedback(name: str, good: bool, comment: str = "", source: str = "owner") -> dict:
    d = find(name)
    if not d:
        raise KeyError(f"技能 {name} 不存在")
    bump(d.name, "good" if good else "bad")
    log_event("skill_feedback", name=d.name, good=bool(good), comment=comment or "", source=source)
    if not good:  # 差评 → 记进待修列表，下一次巡检优先修
        from . import review
        review.mark_needs_fix(d.name, comment)
    return {"success": True, "message": f"已记录{'好评' if good else '差评（下次巡检会优先修复）'}：{d.name}"}


@soul_guard()
def set_pinned(name: str, pinned: bool) -> dict:
    if not find(name):
        raise KeyError(f"技能 {name} 不存在")
    set_usage(name, pinned=bool(pinned))
    return {"success": True}


def stats() -> dict:
    allv = list_skills(include_archived=True)
    active = [s for s in allv if not s["archived"]]
    try:
        pending = {"pending": len(list_pending())}
    except SkillError as exc:
        pending = {"pending": None, "pending_error": str(exc)}
    return {"total": len(active), "archived": len(allv) - len(active),
            "agent_created": sum(1 for s in active if s["created_by"] == "agent"),
            **pending}
