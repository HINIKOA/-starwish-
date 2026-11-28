"""Discover regular transcript files without reading their contents."""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable, Iterator
from datetime import date, timedelta
from pathlib import Path

SourceFile = tuple[Path, float, int]
_JSONL = re.compile(r"^(?!agent-).+\.jsonl$")
_ROLLOUT = re.compile(r"^rollout-.+\.jsonl$")
_DSH = re.compile(r"^session.*\.jsonl(\.zstd)?$")
_SKIP_DIRS = {"subagents", "tool-results", "file-history"}


def regular_stat(path: str | Path) -> os.stat_result:
    try:
        info = os.stat(path)
    except ValueError as exc:
        raise OSError(f"Invalid transcript path: {path!r}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Not a regular transcript file: {path}")
    return info


def _tree(directory: Path, pattern: re.Pattern, depth: int) -> Iterator[SourceFile]:
    try:
        entries = os.scandir(directory)
    except (OSError, ValueError):
        return
    with entries:
        for entry in entries:
            try:
                if depth and entry.name not in _SKIP_DIRS and entry.is_dir(follow_symlinks=False):
                    yield from _tree(Path(entry.path), pattern, depth - 1)
                elif pattern.match(entry.name):
                    info = regular_stat(entry.path)
                    yield Path(entry.path), info.st_mtime, info.st_size
            except OSError:
                continue


def _codex_directories(root: Path, hot_days: float) -> Iterator[Path]:
    today = date.today()
    days = max(1, int(hot_days) + 1)
    for offset in range(days - 1, -2, -1):
        stamp = today - timedelta(days=offset)
        yield root / f"{stamp:%Y}" / f"{stamp:%m}" / f"{stamp:%d}"
    yield root


def discover_files(kind: str, roots: Iterable[Path], hot_days: float) -> Iterator[SourceFile]:
    for root in roots:
        if kind == "codex":
            for directory in _codex_directories(root, hot_days):
                yield from _tree(directory, _ROLLOUT, 0)
        elif kind in ("claude", "workbuddy"):
            yield from _tree(root, _JSONL, 1)
        elif kind == "dsh":
            yield from _tree(root, _DSH, 3)
        elif kind == "opencode":
            try:
                info = regular_stat(root)
            except OSError:
                continue
            yield root, info.st_mtime, info.st_size
