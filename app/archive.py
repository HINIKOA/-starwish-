"""原始对话归档：soul/archive/ 下只追加，不修改、不删除。"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from uuid import uuid4

from . import config
from .db import log_event
from .file_mutex import file_mutex
from .snapshot_guard import soul_guard



def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # OpenAI 多模态 parts
        out = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("text", "input_text"):
                out.append(p.get("text", ""))
            elif isinstance(p, str):
                out.append(p)
        return "\n".join(out)
    return "" if content is None else str(content)


@soul_guard()
def append_messages(messages: list[dict], session: str = "", source: str = "api", day: str | None = None) -> str:
    """把一组消息追加到 archive/YYYY-MM-DD.jsonl，返回相对路径。"""
    config.ensure_dirs()
    day = day or datetime.now().strftime("%Y-%m-%d")
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("归档日期必须是 YYYY-MM-DD")
    path = config.ARCHIVE_DIR / f"{day}.jsonl"
    now = time.time()
    batch = uuid4().hex if not session else ""
    lines = []
    for m in messages:
        txt = _content_text(m.get("content"))
        if not txt.strip():
            continue
        lines.append(json.dumps({"t": m.get("t", now), "session": session, "source": source, "batch": batch,
                                 "role": m.get("role", "user"), "content": txt}, ensure_ascii=False))
    if not lines:
        return ""
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    with file_mutex(config.SOUL_DIR / ".archive.lock"), path.open("a+b") as f:
        if f.seek(0, 2):
            f.seek(-1, 2)
            if f.read(1) != b"\n":
                payload = b"\n" + payload
        f.write(payload)
    rel = path.relative_to(config.SOUL_DIR).as_posix()
    log_event("archive_append", file=rel, n=len(lines), session=session, source=source)
    return rel


@soul_guard()
def append_raw_file(rel_path: str, text: str) -> str:
    """导入的原始文本（如星汐 原始对话/*.txt）存到 archive/imported/...；已存在且内容相同则跳过，不同则追加。"""
    imported = config.ARCHIVE_DIR.resolve() / "imported"
    p = (imported / rel_path).resolve()
    if imported not in p.parents:
        raise ValueError("非法路径")
    p.parent.mkdir(parents=True, exist_ok=True)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    with file_mutex(config.SOUL_DIR / ".archive.lock"):
        if p.exists():
            old = p.read_text("utf-8", errors="replace")
            if text in old:
                return p.relative_to(config.SOUL_DIR).as_posix()
            with p.open("ab") as f:
                f.write(("\n" + text).encode("utf-8"))
        else:
            p.write_bytes(text.encode("utf-8"))
    rel = p.relative_to(config.SOUL_DIR).as_posix()
    log_event("archive_import", file=rel, chars=len(text))
    return rel


def iter_jsonl_files() -> list[Path]:
    if not config.ARCHIVE_DIR.exists():
        return []
    return sorted(p for p in config.ARCHIVE_DIR.rglob("*.jsonl") if p.is_file())


def list_days() -> list[str]:
    return sorted(p.stem for p in config.ARCHIVE_DIR.glob("*.jsonl"))


def jsonl_path(rel: str) -> Path | None:
    try:
        path = (config.SOUL_DIR / rel).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path.suffix == ".jsonl" and config.ARCHIVE_DIR.resolve() in path.parents and path.is_file():
        return path
    return None


def range_digest(lines: list[str]) -> str:
    # A newline added when appending to an imported JSONL does not change the previous row.
    return hashlib.sha256("\n".join(line.rstrip("\r\n") for line in lines).encode("utf-8")).hexdigest()


@soul_guard()
def read_excerpt(rel: str, start: int, end: int, digest: str, limit: int) -> str:
    path = jsonl_path(rel)
    if not path or not 0 <= start < end or limit <= 0:
        return ""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            lines = list(islice(stream, start, end))
        if len(lines) != end - start or range_digest(lines) != digest:
            return ""
        msgs = (json.loads(line) for line in lines)
        return "\n".join(f"{m.get('role', '?')}: {m.get('content', '')}" for m in msgs)[:limit]
    except (OSError, ValueError, AttributeError):
        return ""
