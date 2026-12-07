"""SQLite 存储 + 中文分词（jieba，缺失时退化为二元组 bigram）+ 追加式事件日志。"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime

from . import config
from .events_io import append_event, read_tail_events
from .file_mutex import file_mutex
from .snapshot_guard import soul_guard

_init_lock = threading.Lock()
_initialized_for: str | None = None
FTS_OK = True
STAR_CHANGED = "MAX(created_at, COALESCE(updated_at, 0), COALESCE(deleted_at, 0))"

try:  # jieba 可选
    import jieba  # type: ignore

    jieba.setLogLevel(logging.WARNING)
    HAS_JIEBA = True
except Exception:  # pragma: no cover
    jieba = None
    HAS_JIEBA = False

_STAR_AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS star_add_audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL UNIQUE,
    star_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    attempted INTEGER NOT NULL DEFAULT 0
);
"""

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
""" + _STAR_AUDIT_SCHEMA + """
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
    try:
        conn.execute("PRAGMA synchronous=NORMAL")
    except BaseException:
        conn.close()
        raise
    return conn


def _database_busy(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0)
    return (code & 0xff) in (5, 6) or str(exc).startswith(("database is locked", "database is busy"))


def _enable_wal(conn: sqlite3.Connection, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode != "wal":
                    raise sqlite3.OperationalError("当前数据目录不支持 SQLite WAL，请改用本地磁盘")
            return
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if not _database_busy(exc) or remaining <= 0:
                raise
            time.sleep(min(0.05, remaining))


def _migrate_schema(conn: sqlite3.Connection) -> bool:
    conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(stars)").fetchall()}
    for col, ddl in (("fused_into", "INTEGER"), ("generation", "INTEGER NOT NULL DEFAULT 0"),
                     ("fused_from", "TEXT NOT NULL DEFAULT ''"), ("cat_major", "TEXT NOT NULL DEFAULT ''"),
                     ("cat_minor", "TEXT NOT NULL DEFAULT ''"), ("uid", "TEXT NOT NULL DEFAULT ''")):
        if col not in cols:
            conn.execute(f"ALTER TABLE stars ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stars_fused ON stars(fused_into)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stars_cat ON stars(cat_major, cat_minor)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stars_uid ON stars(uid)")
    pk = [r[1] for r in conn.execute("PRAGMA table_info(embeddings)").fetchall() if r[5]]
    if pk == ["star_id"]:
        conn.execute("ALTER TABLE embeddings RENAME TO embeddings_migrating")
        conn.execute("CREATE TABLE embeddings (star_id INTEGER NOT NULL, model TEXT NOT NULL, vec BLOB NOT NULL, "
                     "PRIMARY KEY (star_id, model))")
        conn.execute("INSERT INTO embeddings SELECT star_id, model, vec FROM embeddings_migrating")
        conn.execute("DROP TABLE embeddings_migrating")
    # A previous nontransactional migration could have left the old table behind.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings_old'").fetchone():
        conn.execute("INSERT OR IGNORE INTO embeddings SELECT star_id, model, vec FROM embeddings_old")
        conn.execute("DROP TABLE embeddings_old")
    _migrate_star_audit(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_emb_model ON embeddings(model)")
    fts = True
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS stars_fts USING fts5(tok, tokenize='unicode61')")
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" not in str(exc):
            raise
        fts = False
    conn.commit()
    return fts


def _migrate_star_audit(conn: sqlite3.Connection) -> None:
    unique_indexes = conn.execute("SELECT name FROM pragma_index_list('star_add_audit') WHERE [unique]=1").fetchall()
    legacy = any(
        [row[0] for row in conn.execute("SELECT name FROM pragma_index_info(?)", (name,))] == ["star_id"]
        for (name,) in unique_indexes
    )
    if legacy:
        high = conn.execute("SELECT MAX(seq) FROM sqlite_sequence WHERE name='star_add_audit'").fetchone()[0]
        conn.execute("ALTER TABLE star_add_audit RENAME TO star_add_audit_legacy")
        conn.execute(_STAR_AUDIT_SCHEMA)
        conn.execute("""INSERT INTO star_add_audit(seq,operation_id,star_id,payload,attempted)
                        SELECT seq,operation_id,star_id,payload,attempted FROM star_add_audit_legacy""")
        conn.execute("DROP TABLE star_add_audit_legacy")
        if high is not None:
            conn.execute("""INSERT INTO sqlite_sequence(name,seq) SELECT 'star_add_audit', ?
                            WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='star_add_audit')""", (high,))
            conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='star_add_audit'", (high,))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_star_add_audit_star ON star_add_audit(star_id)")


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
        try:
            with file_mutex(config.DB_PATH.with_suffix(".schema.lock"), timeout=timeout):
                conn = _connect(timeout)
                try:
                    _enable_wal(conn, timeout)
                    FTS_OK = _migrate_schema(conn)
                    _init_memory_tokens(conn)
                    _init_semantic_revision(conn)
                finally:
                    conn.close()
        except TimeoutError as exc:
            raise TimeoutError("数据目录正在被另一星愿进程升级，请稍后重试") from exc
        except sqlite3.OperationalError as exc:
            if _database_busy(exc):
                raise RuntimeError("数据库仍被占用，未完成初始化，请稍后重试") from exc
            raise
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


def next_star_change(conn: sqlite3.Connection) -> float:
    """Assign an exportable timestamp while holding the SQLite writer lock."""
    latest = conn.execute(
        f"SELECT MAX(changed) FROM (SELECT {STAR_CHANGED} AS changed FROM stars) WHERE changed < ?",
        (math.inf,),
    ).fetchone()[0]
    now = time.time()
    return now if latest is None or now > latest else math.nextafter(latest, math.inf)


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
    if conn.in_transaction:
        # A caller's read snapshot may not be upgradable and its writes must not be committed here.
        clean = conn.execute("SELECT COALESCE(SUM(tokens), 0) FROM star_token_counts").fetchone()[0]
        dirty = conn.execute(
            "SELECT s.content FROM star_token_counts t JOIN stars s ON s.id=t.star_id WHERE t.tokens IS NULL"
        )
        return clean + sum(estimate_tokens(row[0]) for row in dirty)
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
def event_record(etype: str, **data) -> dict:
    rec = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "t": time.time(), "type": etype}
    rec.update(data)
    return rec


def log_event(etype: str, **data) -> None:
    config.ensure_dirs()
    append_event(config.EVENTS_PATH, event_record(etype, **data))


@soul_guard()
def read_events(limit: int = 100) -> list[dict]:
    return read_tail_events(config.EVENTS_PATH, limit)
