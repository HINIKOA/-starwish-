"""Read, rank, and present skill entries without reopening each candidate."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from heapq import nsmallest
from pathlib import Path

from .. import config
from ..db import estimate_tokens, tokenize
from .skill_edits import SUBDIRS
from .skill_format import parse_frontmatter
from .skill_usage import brightness


def _skill_files(root: Path):
    for path in sorted(root.rglob("SKILL.md")):
        parts = path.relative_to(root).parts
        if not any(part.startswith(".") for part in parts[:-1]):
            yield path


def _tags(value) -> list[str]:
    if isinstance(value, str):
        return [tag.strip() for tag in value.split(",") if tag.strip()]
    if isinstance(value, list):
        return [tag for tag in value if isinstance(tag, str)]
    return []


@dataclass(frozen=True)
class Entry:
    directory: Path
    relative: str
    archived: bool
    content: str
    body: str
    frontmatter: dict
    usage: dict
    brightness: float

    @property
    def name(self) -> str:
        return self.directory.name

    @property
    def description(self) -> str:
        return str(self.frontmatter.get("description", ""))

    @property
    def tags(self) -> list[str]:
        return _tags(self.frontmatter.get("tags"))

    @property
    def order(self) -> tuple:
        return self.archived, -self.brightness, self.name

    def summary(self) -> dict:
        stats = self.usage
        return {"name": self.name, "path": self.relative,
                "category": self.relative.split("/")[0] if "/" in self.relative else "",
                "description": self.description, "tags": self.tags, "archived": self.archived,
                "created_by": stats.get("created_by", "owner"),
                **{key: stats.get(key, 0) for key in ("views", "injections", "patches", "good", "bad")},
                **{key: stats.get(key) for key in ("created_at", "updated_at", "last_used")},
                "brightness": self.brightness, "tokens": estimate_tokens(self.content),
                "pinned": bool(stats.get("pinned"))}

    def detail(self) -> dict:
        files = sorted(path.relative_to(self.directory).as_posix()
                       for name in SUBDIRS for path in (self.directory / name).rglob("*") if path.is_file())
        return {**self.summary(), "content": self.content, "body": self.body,
                "frontmatter": self.frontmatter, "files": files}


class SkillCatalog:
    def __init__(self, live, archive, usage):
        self.live = live
        self.archive = archive
        self.usage = usage

    def _paths(self, include_archived: bool):
        yield from self._root_paths(self.live(), False)
        if include_archived:
            yield from self._root_paths(self.archive(), True)

    @staticmethod
    def _root_paths(root: Path, archived: bool):
        for path in _skill_files(root):
            yield path, path.parent.relative_to(root).as_posix(), archived

    def _find(self, name: str, include_archived: bool):
        return next((record for record in self._paths(include_archived)
                     if name in (record[0].parent.name, record[1])), None)

    def find(self, name: str, include_archived: bool = False) -> Path | None:
        record = self._find(name, include_archived)
        return record[0].parent if record else None

    def active_content(self, name: str) -> str:
        record = self._find(name, False)
        if record is None:
            return ""
        try:
            return record[0].read_text("utf-8-sig")
        except FileNotFoundError:
            return ""

    @staticmethod
    def _read(record, usage: dict, memory: dict, now: float) -> Entry:
        path, relative, archived = record
        content = path.read_text("utf-8-sig")
        fm, body = parse_frontmatter(content)
        stats = usage.get(path.parent.name, {})
        rank = brightness(stats, now, memory=memory) if stats else 1.0
        return Entry(path.parent, relative, archived, content, body, fm, stats, rank)

    def _entries(self, include_archived: bool = False):
        usage, memory, now = self.usage(), config.load_config()["memory"], time.time()
        for record in self._paths(include_archived):
            try:
                yield self._read(record, usage, memory, now)
            except FileNotFoundError:
                continue  # The skill may have been archived during enumeration.

    def list(self, include_archived: bool = False) -> list[dict]:
        return sorted((entry.summary() for entry in self._entries(include_archived)),
                      key=lambda item: (item["archived"], -item["brightness"], item["name"]))

    def view(self, name: str) -> dict:
        record = self._find(name, True)
        if record is None:
            raise KeyError(f"技能 {name} 不存在")
        try:
            return self._read(record, self.usage(), config.load_config()["memory"], time.time()).detail()
        except FileNotFoundError as exc:
            raise KeyError(f"技能 {name} 不存在") from exc

    def relevant(self, query: str, k: int = 5, min_score: float = 0.12) -> list[tuple[float, dict]]:
        terms = set(tokenize(query or ""))
        if not terms:
            return []
        scores = self._scores(terms, min_score)
        order = self._hit_order
        hits = nsmallest(k, scores, key=order) if k >= 0 else sorted(scores, key=order)[:k]
        return [(score, entry.summary()) for score, entry in hits]

    @staticmethod
    def _hit_order(hit: tuple[float, Entry]) -> tuple:
        return -hit[0], hit[1].order

    def _scores(self, terms: set[str], min_score: float):
        scale = min(len(terms), 12)
        for entry in self._entries():
            tokens = set(tokenize(" ".join((entry.name.replace("-", " "), entry.description, *entry.tags))))
            common = terms & tokens
            if common:
                score = len(common) / math.sqrt(len(tokens) * scale)
                score *= 1 + 0.2 * min(1.0, entry.brightness / 1.5)
                if score >= min_score:
                    yield round(score, 4), entry

    def scoped_contents(self, field: str, marker: str, *, limit: int, max_chars: int) -> dict[str, str]:
        matches = nsmallest(limit, self._scoped(field, marker, max_chars), key=lambda entry: entry.order)
        return {entry.name: entry.content for entry in matches}

    def _scoped(self, field: str, marker: str, max_chars: int):
        seen = set()
        for entry in self._entries():
            if entry.name in seen:
                continue
            seen.add(entry.name)
            if entry.frontmatter.get(field) == marker and len(entry.content) <= max_chars:
                yield entry
