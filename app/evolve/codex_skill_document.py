"""Bind a Codex review skill document to its name and workspace marker."""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import guard
from .skill_format import normalize_newlines, parse_frontmatter, validate_content

SCOPE_FIELD = "starwish_workspace"
_UNSAFE = re.compile(
    r"(?i)\b(?:sudo|runas|escalat(?:e|ion)|bypass)\b"
    r"|(?:提权|绕过(?:审批|权限|保护)|跳过(?:审批|确认)|禁用(?:沙箱|审批)|管理员权限)"
)


@dataclass(frozen=True)
class ScopedSkill:
    name: str
    marker: str

    def _owns(self, fields: dict) -> bool:
        return (fields.get("name"), fields.get(SCOPE_FIELD)) == (self.name, self.marker)

    def matches(self, text: str) -> bool:
        text = normalize_newlines(text)
        if not self._owns(validate_content(text)) or _UNSAFE.search(text):
            return False
        return guard.scan_files({"SKILL.md": text})["verdict"] == "safe"

    def introduce(self, text: str) -> str | None:
        if len(text) > 3000 or SCOPE_FIELD in text:
            return None
        first, newline, rest = normalize_newlines(text).lstrip("\ufeff").partition("\n")
        if not newline or first != "---":
            return None
        scoped = f"{first}\n{SCOPE_FIELD}: {self.marker}\n{rest}"
        return scoped if self.matches(scoped) else None

    def accepts_replacement(self, current: str, old: str, new: str) -> bool:
        if SCOPE_FIELD in old or SCOPE_FIELD in new or current.count(old) != 1:
            return False
        fields, _ = parse_frontmatter(current)
        return self._owns(fields) and self.matches(current.replace(old, new, 1))
