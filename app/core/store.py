"""核心记忆 · 存储层：三段恒定内容（core.json 为唯一真源，core.md 为只读镜像）。"""
from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager

from .. import config
from ..db import estimate_tokens
from ..file_mutex import file_mutex
from ..snapshot_guard import soul_guard

SECTIONS = {
    "identity": "AI身份与名字",
    "owner": "主人是谁及称呼",
    "preferences": "主人的喜好",
}
# 分区别名（指令里可以用中文简称）
_ALIASES = {v: k for k, v in SECTIONS.items()}
_ALIASES.update({
    "身份": "identity", "AI身份": "identity", "名字": "identity", "ai": "identity", "AI": "identity", "我是谁": "identity",
    "主人": "owner", "称呼": "owner", "主人是谁": "owner", "对方": "owner",
    "喜好": "preferences", "偏好": "preferences", "爱好": "preferences", "pref": "preferences", "prefs": "preferences",
})

_write_lock = threading.RLock()


@contextmanager
def write_lock():
    with soul_guard(), _write_lock, file_mutex(config.CORE_JSON.with_suffix(".lock")):
        yield


class CoreCorruptError(ValueError):
    pass


class CoreLockedError(Exception):
    pass


class CoreEditPendingError(RuntimeError):
    """The durable edit intent exists, but its delivery is not confirmed."""

    def __init__(self, rev: int, operation_id: str):
        self.rev = rev
        self.operation_id = operation_id
        super().__init__(f"核心修改 r{rev} 已提交，待恢复并补记审计，请勿重复提交。")

    def result(self) -> dict:
        return {"committed": True, "audit_pending": True, "rev": self.rev,
                "operation_id": self.operation_id}


class ConfirmRequiredError(Exception):
    pass


def norm_section(section: str) -> str:
    s = (section or "").strip()
    if s in SECTIONS:
        return s
    if s in _ALIASES:
        return _ALIASES[s]
    if s.lower() in _ALIASES:
        return _ALIASES[s.lower()]
    raise ValueError(f"未知的核心记忆分区：{section}（只有 identity 身份 / owner 主人 / preferences 喜好）")


def default_core() -> dict:
    return {
        "version": 2,
        "rev": 0,
        "locked": False,
        "updated_at": None,
        "sections": {k: {"title": v, "content": ""} for k, v in SECTIONS.items()},
    }


def load_core() -> dict:
    with write_lock():
        from .proposals import recover_pending_decisions
        recover_pending_decisions()
        return _load_core()


def _load_core(*, require_existing: bool = False) -> dict:
    config.ensure_dirs()
    if not config.CORE_JSON.exists():
        if require_existing:
            raise CoreCorruptError("待恢复提案缺少正在使用的核心记忆文件")
        with write_lock():
            if not config.CORE_JSON.exists():
                core = default_core()
                write_core(core)
                return core
    try:
        core = json.loads(config.CORE_JSON.read_text("utf-8"))
        sections = core.get("sections", {})
        rev = int(core.get("rev") or 0)
        values = {key: (sections.get(key) or {}).get("content", "") for key in SECTIONS}
        if not all(isinstance(value, str) for value in values.values()):
            raise TypeError("core section content must be text")
    except (UnicodeError, ValueError, TypeError, AttributeError) as exc:
        raise CoreCorruptError("核心记忆文件损坏，已保留原文件，请从备份恢复") from exc
    base = default_core()
    base.update({k: v for k, v in core.items() if k != "sections"})
    base["version"] = 2
    base["rev"] = rev
    for k in SECTIONS:  # 严格只有三段
        base["sections"][k]["content"] = values[k]
    return base


def sections_of(core: dict) -> dict:
    return {k: core["sections"][k]["content"] for k in SECTIONS}


def render_md(core: dict) -> str:
    lines = ["# 星愿 · 核心记忆", "",
             f"> 版本 r{core.get('rev', 0)}{' · 🔒已上锁' if core.get('locked') else ''}。"
             "本文件由 core.json 自动生成，请在面板「核心记忆」模块或用主人指令修改（直接改此文件不会生效）。", ""]
    for k, title in SECTIONS.items():
        lines += [f"## {title}", "", core["sections"][k]["content"].strip() or "（空）", ""]
    return "\n".join(lines)


def write_core(core: dict) -> None:
    with write_lock():
        config._atomic_write_json(config.CORE_JSON, core)
        try:
            write_core_mirror(core)
        except OSError as exc:
            logging.getLogger(__name__).warning("Core mirror update failed: %s", exc)


def write_core_mirror(core: dict) -> None:
    config._atomic_write_text(config.CORE_MD, render_md(core))


def core_text(core: dict | None = None) -> str:
    """注入用的精简文本（token 极少）。"""
    core = core or load_core()
    parts = []
    for k, title in SECTIONS.items():
        c = core["sections"][k]["content"].strip()
        if c:
            parts.append(f"▸{title}：{c}")
    if not parts:
        return ""
    return "【星愿·核心记忆（恒定）】\n" + "\n".join(parts)


def core_tokens() -> int:
    return estimate_tokens(core_text())
