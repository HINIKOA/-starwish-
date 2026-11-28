"""Prepare validated edits without mutating the live skill directory."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .fuzzy import fuzzy_find_and_replace
from .skill_format import SkillError, validate_content

MAX_FILE = 1_048_576
SUBDIRS = {"references", "templates", "scripts", "assets"}


def safe_target(directory: Path, file_path: str | None) -> Path:
    path = (file_path or "").replace("\\", "/").strip("/")
    parts = Path(path).parts
    if not parts or ".." in parts:
        raise SkillError("路径不合法（不允许 ..）")
    if parts == ("SKILL.md",):
        return directory / "SKILL.md"
    if parts[0] not in SUBDIRS or len(parts) < 2:
        raise SkillError(f"辅助文件必须放在 {', '.join(sorted(SUBDIRS))} 之一下面，例如 references/notes.md")
    root = directory.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root) or target == root:
        raise SkillError("路径越界")
    return target


class PatchMismatch(SkillError):
    def __init__(self, message: str, preview: str):
        super().__init__(message)
        self.preview = preview


@dataclass(frozen=True)
class FileEdit:
    target: Path
    text: str
    label: str
    strategy: str = ""
    count: int = 1

    @classmethod
    def write(cls, directory: Path, op: dict) -> FileEdit:
        text = op.get("file_content")
        if text is None:
            raise SkillError("write_file 需要 file_content")
        if len(text.encode("utf-8")) > MAX_FILE:
            raise SkillError("辅助文件最大 1 MiB")
        label = op.get("file_path")
        target = safe_target(directory, label)
        if target.name == "SKILL.md":
            validate_content(text)
        return cls(target, text, label)

    @classmethod
    def patch(cls, directory: Path, op: dict) -> FileEdit:
        content, old_string = op.get("content"), op.get("old_string")
        if op["action"] == "edit" or (content and not old_string):
            text = content or ""
            validate_content(text)
            return cls(directory / "SKILL.md", text, "SKILL.md", "rewrite")
        return cls._replace(directory, op)

    @classmethod
    def _replace(cls, directory: Path, op: dict) -> FileEdit:
        label = op.get("file_path") or "SKILL.md"
        target = safe_target(directory, label)
        if not target.exists():
            raise SkillError(f"文件 {label} 不存在")
        new_string = op.get("new_string")
        if new_string is None:
            raise SkillError("patch 需要 new_string（空字符串表示删除）")
        old_text = target.read_text("utf-8-sig")
        text, count, strategy, error = fuzzy_find_and_replace(
            old_text, op.get("old_string") or "", new_string, op.get("replace_all", False),
        )
        if error:
            raise PatchMismatch(error, old_text[:500])
        if target in (directory / "SKILL.md", directory.resolve() / "SKILL.md"):
            try:
                validate_content(text)
            except SkillError as exc:
                raise SkillError(f"这个补丁会破坏 SKILL.md 结构：{exc}") from exc
        return cls(target, text, label, strategy, count)
