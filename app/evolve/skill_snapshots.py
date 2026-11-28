"""Capture text history and validate rollback plans before changing skill files."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from .skill_edits import MAX_FILE
from .skill_file_transaction import apply_files
from .skill_format import SkillError, validate_content

_BINARY = "（二进制文件）"


def _text_files(directory: Path):
    root = directory
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or path.resolve() != path:
            continue
        if path.is_file() and path.stat().st_size <= MAX_FILE:
            relative = path.relative_to(root).as_posix()
            try:
                yield relative, path.read_text("utf-8")
            except UnicodeDecodeError:
                yield relative, _BINARY


def snapshot(directory: Path | None) -> dict:
    return dict(_text_files(directory.resolve())) if directory is not None else {}


def _target(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or "\\" in relative or ":" in relative:
        raise SkillError("历史快照包含无效路径")
    key = PurePosixPath(relative)
    if not key.parts or key.is_absolute() or ".." in key.parts or PureWindowsPath(relative).is_reserved():
        raise SkillError("历史快照包含无效路径")
    return root.joinpath(*key.parts)


def _check_target(root: Path, path: Path) -> None:
    if path.resolve() != path:
        raise SkillError("历史快照路径包含链接")
    if path.is_dir() or any(parent.is_file() for parent in path.parents if parent.is_relative_to(root)):
        raise SkillError("历史快照路径与现有文件或目录冲突")


def _validate_text(text) -> None:
    if not isinstance(text, str):
        raise SkillError("历史快照包含无效内容")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise SkillError("历史快照包含非 UTF-8 内容") from exc
    if size > MAX_FILE:
        raise SkillError("历史快照包含超限文件")


@dataclass(frozen=True)
class RestorePlan:
    directory: Path
    before: dict[str, str]
    changes: dict[Path, str | None]

    @classmethod
    def prepare(cls, current: Path, desired) -> RestorePlan:
        if not isinstance(desired, dict) or not isinstance(desired.get("SKILL.md"), str):
            raise SkillError("历史快照缺少有效的 SKILL.md")
        validate_content(desired["SKILL.md"])
        root = current.resolve()
        before = dict(_text_files(root))
        existing = {root / relative: text for relative, text in before.items()}
        targets = _desired_files(root, desired)
        changes = _diff_files(existing, targets)
        return cls(root, before, changes)

    def apply(self, write, finish=None) -> Path:
        for path in self.changes:
            _check_target(self.directory, path)
        return apply_files(self.directory, self.changes, write, finish)


def _desired_files(root: Path, desired: dict) -> dict[Path, str]:
    targets = {}
    for key, text in desired.items():
        target = _target(root, key)
        if target in targets:
            raise SkillError("历史快照包含重复路径")
        _validate_text(text)
        _check_target(root, target)
        targets[target] = text
    if any(parent in targets for path in targets for parent in path.parents):
        raise SkillError("历史快照包含文件和目录冲突")
    return targets


def _diff_files(before: dict[Path, str], targets: dict[Path, str]) -> dict[Path, str | None]:
    changes: dict[Path, str | None] = {}
    for path, text in targets.items():
        previous = before.get(path)
        if previous == text:
            continue
        if text == _BINARY or (path.is_file() and previous in (None, _BINARY)):
            raise SkillError("历史不包含二进制或超限文件的可恢复内容")
        changes[path] = text
    changes.update(dict.fromkeys(path for path, text in before.items() if path not in targets and text != _BINARY))
    return changes


class SkillMoveConflict(SkillError):
    pass


def skill_move_target(directory: Path, source: Path, destination: Path) -> Path:
    relative = directory.relative_to(source).as_posix()
    root = destination.resolve()
    target = root / relative
    if destination.is_symlink() or directory.is_symlink() or target.resolve() != target or os.path.lexists(target):
        raise SkillMoveConflict("目标技能目录已存在或包含链接，未移动任何文件")
    return target


def move_skill(directory: Path, source: Path, destination: Path) -> Path:
    target = skill_move_target(directory, source, destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Both trees are in the soul; never fall back to copying or deleting a conflicting directory.
    try:
        return directory.rename(target)
    except FileExistsError as exc:
        raise SkillMoveConflict("目标技能目录已存在，未移动任何文件") from exc
