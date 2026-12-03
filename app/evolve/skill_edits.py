"""Prepare validated edits without mutating the live skill directory."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from .fuzzy import fuzzy_find_and_replace
from .skill_format import SkillError, validate_content

MAX_FILE = 1_048_576
SUBDIRS = {"references", "templates", "scripts", "assets"}


def _relative_parts(file_path: str | None) -> tuple[str, ...]:
    path = PurePosixPath((file_path or "").replace("\\", "/"))
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise SkillError("路径必须为非空的相对路径（不允许 ..）")
    if any(":" in part or "\x00" in part or PureWindowsPath(part).is_reserved() for part in path.parts):
        raise SkillError("路径包含不可用的文件名")
    return path.parts


def _check_location(parts: tuple[str, ...]) -> None:
    if parts == ("SKILL.md",):
        return
    if parts[0] not in SUBDIRS or len(parts) < 2:
        raise SkillError(f"辅助文件必须放在 {', '.join(sorted(SUBDIRS))} 之一下面，例如 references/notes.md")


def safe_target(directory: Path, file_path: str | None) -> Path:
    parts = _relative_parts(file_path)
    _check_location(parts)
    target = directory.resolve().joinpath(*parts)
    try:
        if target.resolve() != target:
            raise SkillError("技能文件路径不能经过链接或重定向")
    except (OSError, RuntimeError) as exc:
        raise SkillError("无法验证技能文件路径") from exc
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
            return cls(safe_target(directory, "SKILL.md"), text, "SKILL.md", "rewrite")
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
