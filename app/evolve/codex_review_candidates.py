"""Validate model-produced and queued skill changes against workspace scope."""
from __future__ import annotations

import hashlib
import os
from itertools import islice

from . import skills
from .codex_skill_document import SCOPE_FIELD, ScopedSkill


class InvalidReviewOutput(ValueError):
    pass


def scope_mark(workspace: str) -> str:
    return hashlib.sha256(os.fsencode(workspace)).hexdigest()


def catalog(marker: str) -> dict:
    return skills.scoped_contents(SCOPE_FIELD, marker, limit=4, max_chars=3000)


def _patch(op: dict, current: str, marker: str) -> dict | None:
    old, new = op.get("old_string"), op.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str) or not old or old == new:
        return None
    name = op["name"]
    if ScopedSkill(name, marker).accepts_replacement(current, old, new):
        return {"action": "patch", "name": name, "old_string": old, "new_string": new}
    return None


def _create(op: dict, marker: str) -> dict | None:
    name, content = op["name"], op.get("content")
    if not isinstance(content, str) or skills.find(name, include_archived=True):
        return None
    scoped = ScopedSkill(name, marker).introduce(content)
    if scoped is not None:
        return {"action": "create", "name": name, "content": scoped}
    return None


def _candidate(op: dict, existing: dict, marker: str) -> dict | None:
    name = op["name"]
    skills.validate_name(name)
    if op.get("action") == "create":
        return _create(op, marker)
    if op.get("action") == "patch" and name in existing:
        return _patch(op, existing[name], marker)
    return None


def _named_operation(op) -> bool:
    return isinstance(op, dict) and isinstance(op.get("name"), str)


def _validated_candidates(offers: list, existing: dict, marker: str):
    seen = set()
    for op in offers:
        if not _named_operation(op) or op["name"] in seen:
            continue
        try:
            validated = _candidate(op, existing, marker)
        except (skills.SkillError, ValueError):
            continue
        if validated is not None:
            seen.add(op["name"])
            yield validated


def operations(data, existing: dict, marker: str, limit: int) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        raise InvalidReviewOutput("Invalid scoped review output")
    return list(islice(_validated_candidates(data["skills"][:20], existing, marker), max(0, limit)))


def approval_allowed(op, marker: str) -> bool:
    if not _named_operation(op):
        return False
    name = op["name"]
    try:
        skills.validate_name(name)
        if op.get("action") == "patch":
            return _patch(op, skills.active_content(name), marker) == op
        if op.get("action") == "create" and isinstance(op.get("content"), str):
            return op.keys() == {"action", "name", "content"} and ScopedSkill(name, marker).matches(op["content"])
    except (skills.SkillError, ValueError):
        return False
    return False
