"""Apply prepared skill file edits with in-process failure compensation."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .skill_format import SkillError
from .skill_storage import atomic_write


def _restore(undo: list[tuple[Path, bytes | None]], directory: Path) -> None:
    failed = []
    for path, previous in reversed(undo):
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, previous)
        except OSError:
            failed.append(path.relative_to(directory).as_posix())
    if failed:
        raise SkillError(f"技能回滚未完成，且补偿失败：{', '.join(failed)}")


def apply_files(directory: Path, changes: dict[Path, str | None],
                write: Callable[[Path, str], None], finish: Callable[[], Path] | None) -> Path:
    undo: list[tuple[Path, bytes | None]] = []
    try:
        for path, text in changes.items():
            previous = path.read_bytes() if path.exists() else None
            if text is None:
                path.unlink()
            else:
                write(path, text)
            undo.append((path, previous))
        return directory if finish is None else finish()
    except BaseException:
        _restore(undo, directory)
        raise
