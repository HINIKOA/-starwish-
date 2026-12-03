"""SQLite 存储 + 中文分词（jieba，缺失时退化为二元组 bigram）+ 追加式事件日志。"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from . import config
from .events_io import append_event
from .snapshot_guard import soul_guard

_init_lock = threading.Lock()
_initialized_for: str | None = None
FTS_OK = True

try:  # jieba 可选
    import jieba  # type: ignore

    jieba.setLogLevel(logging.WARNING)
    HAS_JIEBA = True
except Exception:  # pragma: no cover
    jieba = None
    HAS_JIEBA = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS stars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL,
    last_recalled_at REAL,
    recall_count INTEGER NOT NULL DEFAULT 0,
    importance INTEGER NOT NULL DEFAULT 3,
    boost REAL NOT NULL DEFAULT 1.0,
    source TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT '',
    hash TEXT NOT NULL DEFAULT '',
    deleted_at REAL,
    tok TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_stars_created ON stars(created_at);
CREATE INDEX IF NOT EXISTS idx_stars_hash ON stars(hash);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    section TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'append',
    content TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS embeddings (
    star_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    vec BLOB NOT NULL,
    PRIMARY KEY (star_id, model)
);
CREATE TABLE IF NOT EXISTS archive_chunks (
    archive_path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (archive_path, start_line, end_line)
);
CREATE INDEX IF NOT EXISTS idx_archive_chunks_end ON archive_chunks(archive_path, end_line);
CREATE TABLE IF NOT EXISTS star_archive_refs (
    star_id INTEGER PRIMARY KEY,
    archive_path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    digest TEXT NOT NULL
);
"""


def _connect(timeout: float = 30) -> sqlite3.Connection:
    conn = sqlite3.connect(str(config.DB_PATH), timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _init_memory_tokens(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    existing = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='star_token_counts'"
    ).fetchone()
    conn.execute("CREATE TABLE IF NOT EXISTS star_token_counts (star_id INTEGER PRIMARY KEY, tokens INTEGER)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_star_tokens_dirty ON star_token_counts(star_id) WHERE tokens IS NULL")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS star_tokens_insert AFTER INSERT ON stars BEGIN
            DELETE FROM star_token_counts WHERE star_id = NEW.id;
            INSERT INTO star_token_counts(star_id)
                SELECT NEW.id WHERE NEW.deleted_at IS NULL AND NEW.fused_into IS NULL;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS star_tokens_update AFTER UPDATE OF id, content, deleted_at, fused_into ON stars
        WHEN OLD.id != NEW.id OR OLD.content IS NOT NEW.content
            OR OLD.deleted_at IS NOT NEW.deleted_at OR OLD.fused_into IS NOT NEW.fused_into
        BEGIN
            DELETE FROM star_token_counts WHERE star_id = OLD.id;
            INSERT OR REPLACE INTO star_token_counts(star_id)
                SELECT NEW.id WHERE NEW.deleted_at IS NULL AND NEW.fused_into IS NULL;
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS star_tokens_delete AFTER DELETE ON stars BEGIN
            DELETE FROM star_token_counts WHERE star_id = OLD.id;
        END
    """)
    if not existing:
        conn.execute("INSERT INTO star_token_counts(star_id) SELECT id FROM stars WHERE "
                     "deleted_at IS NULL AND fused_into IS NULL")
    conn.commit()


def _init_semantic_revision(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS semantic_revision (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            stamp BLOB NOT NULL
        );
        INSERT OR IGNORE INTO semantic_revision VALUES (1, randomblob(16));
        CREATE TRIGGER IF NOT EXISTS semantic_vectors_insert AFTER INSERT ON embeddings BEGIN
            UPDATE semantic_revision SET stamp=randomblob(16) WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS semantic_vectors_update AFTER UPDATE ON embeddings BEGIN
            UPDATE semantic_revision SET stamp=randomblob(16) WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS semantic_vectors_delete AFTER DELETE ON embeddings BEGIN
            UPDATE semantic_revision SET stamp=randomblob(16) WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS semantic_stars_insert AFTER INSERT ON stars BEGIN
            UPDATE semantic_revision SET stamp=randomblob(16) WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS semantic_stars_update AFTER UPDATE OF id, deleted_at, fused_into ON stars
        WHEN OLD.id != NEW.id OR OLD.deleted_at IS NOT NEW.deleted_at OR OLD.fused_into IS NOT NEW.fused_into BEGIN
            UPDATE semantic_revision SET stamp=randomblob(16) WHERE singleton=1;
        END;
        CREATE TRIGGER IF NOT EXISTS semantic_stars_delete AFTER DELETE ON stars BEGIN
            UPDATE semantic_revision SET stamp=randomblob(16) WHERE singleton=1;
        END;
        COMMIT;
    """)


def init_db(*, force: bool = False, timeout: float = 30) -> None:
    with soul_guard():
        _init_db(force=force, timeout=timeout)


def _init_db(*, force: bool = False, timeout: float = 30) -> None:
    global _initialized_for, FTS_OK
    with _init_lock:
        key = str(config.DB_PATH)
        if not force and _initialized_for == key and config.DB_PATH.exists():
            return
        config.ensure_dirs()
        conn = _connect(timeout)
        try:
            conn.executescript(SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(stars)").fetchall()}
            for col, ddl in (("fused_into", "INTEGER"), ("generation", "INTEGER NOT NULL DEFAULT 0"),
                             ("fused_from", "TEXT NOT NULL DEFAULT ''"),
                             ("cat_major", "TEXT NOT NULL DEFAULT ''"), ("cat_minor", "TEXT NOT NULL DEFAULT ''"),
                             ("uid", "TEXT NOT NULL DEFAULT ''")):
                if col not in cols:  # v0.6.0 星辰融合 / v0.11.0 星系分类（旧灵魂包自动升级）
                    conn.execute(f"ALTER TABLE stars ADD COLUMN {col} {ddl}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stars_fused ON stars(fused_into)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stars_cat ON stars(cat_major, cat_minor)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stars_uid ON stars(uid)")
            pk = [r[1] for r in conn.execute("PRAGMA table_info(embeddings)").fetchall() if r[5]]
            if pk == ["star_id"]:  # v0.7.0：每颗星可以同时存多种向量模型（切换档位不丢旧向量）
                conn.executescript(
                    "ALTER TABLE embeddings RENAME TO embeddings_old;"
                    "CREATE TABLE embeddings (star_id INTEGER NOT NULL, model TEXT NOT NULL, vec BLOB NOT NULL, PRIMARY KEY (star_id, model));"
                    "INSERT OR IGNORE INTO embeddings SELECT star_id, model, vec FROM embeddings_old;"
                    "DROP TABLE embeddings_old;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_emb_model ON embeddings(model)")
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS stars_fts USING fts5(tok, tokenize='unicode61')"
                )
                FTS_OK = True
            except sqlite3.OperationalError:
                FTS_OK = False
            conn.commit()
            _init_memory_tokens(conn)
            _init_semantic_revision(conn)
        finally:
            conn.close()
        _initialized_for = key


@contextmanager
def get_conn(*, timeout: float = 30):
    with soul_guard():
        init_db(timeout=timeout)
        conn = _connect(timeout)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---------------- 分词 ----------------
_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")
_WORD = re.compile(r"[A-Za-z0-9_]+")
_PUNCT = re.compile(r"^[\W_]+$", re.UNICODE)


def bigrams(text: str) -> list[str]:
    out = []
    for run in _CJK.findall(text or ""):
        if len(run) == 1:
            continue
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


STOP_CHARS = set("的了是在我你他她它和与也就都而及着啊吗呢吧呀哦嗯这那有个一不人们之其为以于上下")


def unigrams(text: str) -> list[str]:
    return [ch for run in _CJK.findall(text or "") for ch in run if ch not in STOP_CHARS]


def tokenize(text: str, with_unigrams: bool = False) -> list[str]:
    """索引用：jieba 搜索模式分词 + CJK 二元组(+单字) + 英文/数字词，全部小写。"""
    text = text or ""
    toks: list[str] = []
    if HAS_JIEBA:
        for t in jieba.cut_for_search(text):
            t = t.strip().lower()
            if not t or _PUNCT.match(t):
                continue
            if _CJK.fullmatch(t) and len(t) < 2:
                continue
            toks.append(t)
    toks.extend(bigrams(text))
    toks.extend(w.lower() for w in _WORD.findall(text))
    if with_unigrams:
        toks.extend(unigrams(text))
    return toks


def tok_string(text: str) -> str:
    return " ".join(tokenize(text, with_unigrams=True))


def query_terms(query: str) -> list[str]:
    seen, out = set(), []
    for t in tokenize(query):
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:64]


def fts_query(query: str, unigram: bool = False) -> str:
    terms = list(dict.fromkeys(unigrams(query)))[:32] if unigram else query_terms(query)
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)


def jaccard(a: str, b: str) -> float:
    sa, sb = set(bigrams(a)) | set(_WORD.findall((a or "").lower())), set(bigrams(b)) | set(_WORD.findall((b or "").lower()))
    if not sa or not sb:
        return 1.0 if (a or "").strip() == (b or "").strip() else 0.0
    return len(sa & sb) / len(sa | sb)


def estimate_tokens(text: str) -> int:
    """粗估 token：汉字约 1 个/字，其他约 3.5 字符/个（偏保守）。"""
    if not text:
        return 0
    cjk = sum(len(r) for r in _CJK.findall(text))
    other = len(text) - cjk
    return int(cjk + other / 3.5 + 0.999)


def active_memory_tokens(conn: sqlite3.Connection) -> int:
    """Start the stats snapshot and refresh only changed active bodies."""
    conn.execute("BEGIN")
    if conn.execute("SELECT 1 FROM star_token_counts WHERE tokens IS NULL LIMIT 1").fetchone():
        # Upgrade before reading dirty rows; another process may have refreshed them already.
        conn.rollback()
        conn.execute("BEGIN IMMEDIATE")
        while rows := conn.execute(
            "SELECT t.star_id, s.content FROM star_token_counts t JOIN stars s ON s.id=t.star_id "
            "WHERE t.tokens IS NULL LIMIT 512"
        ).fetchall():
            conn.executemany("UPDATE star_token_counts SET tokens=? WHERE star_id=?",
                             ((estimate_tokens(content), sid) for sid, content in rows))
    return conn.execute("SELECT COALESCE(SUM(tokens), 0) FROM star_token_counts").fetchone()[0]


# ---------------- 事件日志（只追加，永久可追溯） ----------------
def log_event(etype: str, **data) -> None:
    config.ensure_dirs()
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "t": time.time(), "type": etype}
    rec.update(data)
    append_event(config.EVENTS_PATH, rec)


@soul_guard()
def read_events(limit: int = 100) -> list[dict]:
    if not config.EVENTS_PATH.exists():
        return []
    with open(config.EVENTS_PATH, "rb") as f:
        lines = f.readlines()[-limit:]
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out
