"""Decide which requested skill changes need owner approval before mutation."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


ARCHIVE_ACTIONS = frozenset({"archive", "delete"})


@dataclass(frozen=True)
class Admission:
    denied: str = ""
    approval: str = ""


def admit(config: dict, action: str, *, owner: bool, owner_skill: Callable[[], bool]) -> Admission:
    if owner:
        return Admission()
    if not config.get("enabled", True):
        return Admission(denied="自进化已在设置中关闭，AI 不能修改技能")
    if action in ARCHIVE_ACTIONS and owner_skill():
        return Admission(approval="AI 想归档主人创建的技能，需要主人批准")
    if config.get("approval", "auto") == "always":
        return Admission(approval="设置为「AI 的所有技能修改都需主人批准」")
    return Admission()
