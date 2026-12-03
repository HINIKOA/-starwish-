"""Transactional storage for Codex review turns and batch leases."""
from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from typing import NamedTuple

from .. import config
from ..db import get_conn
from ..snapshot_guard import soul_guard

LEASE_SECONDS = 300


class ReviewBatch(NamedTuple):
    scope: tuple[str, str]
    token: str
    through: int
    count: int
    samples: list[tuple[str, str | None]]


@contextmanager
def read_snapshot(timeout: float = 0.25):
    uri = config.DB_PATH.as_uri() + "?mode=ro"
    with soul_guard(), closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
        db.execute("BEGIN")
        yield db


def has_turns_table() -> bool:
    if not config.DB_PATH.is_file():
        return False
    with read_snapshot(timeout=0.5) as db:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_review_turns'").fetchone() is not None


@contextmanager
def transaction():
    with get_conn(timeout=0.25) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS codex_review_turns (
            seq INTEGER PRIMARY KEY, workspace TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
            source TEXT NOT NULL, user_text TEXT, reply_text TEXT, reviewed INTEGER NOT NULL DEFAULT 0,
            UNIQUE(workspace,session_id,turn_id))""")
        db.execute("""CREATE INDEX IF NOT EXISTS codex_review_pending
                      ON codex_review_turns(workspace, session_id, reviewed, seq)""")
        db.execute("""CREATE TABLE IF NOT EXISTS codex_review_jobs (
            workspace TEXT NOT NULL, session_id TEXT NOT NULL, token TEXT NOT NULL,
            phase TEXT NOT NULL, until REAL NOT NULL, through_seq INTEGER,
            PRIMARY KEY(workspace,session_id))""")
        if "through_seq" not in {row[1] for row in db.execute("PRAGMA table_info(codex_review_jobs)")}:
            db.execute("ALTER TABLE codex_review_jobs ADD COLUMN through_seq INTEGER")
        yield db


def append_turn(db, scope, turn_id: str, user: str, reply: str, cap: int) -> int:
    added = db.execute("""INSERT OR IGNORE INTO codex_review_turns
                   (workspace,session_id,turn_id,source,user_text,reply_text) VALUES (?,?,?,'watch:codex',?,?)""",
                       (*scope, turn_id, user, reply)).rowcount
    if not added:
        return 0
    db.execute("""UPDATE codex_review_turns SET user_text=NULL,reply_text=NULL
                   WHERE workspace=? AND session_id=? AND reviewed=0 AND user_text IS NOT NULL
                   AND seq IN (SELECT seq FROM codex_review_turns WHERE workspace=? AND session_id=?
                               AND reviewed=0 ORDER BY seq DESC LIMIT -1 OFFSET ?)""", (*scope, *scope, cap))
    return db.execute("""SELECT COUNT(*) FROM codex_review_turns
                         WHERE workspace=? AND session_id=? AND reviewed=0""", scope).fetchone()[0]


def claim(interval: int, *, only_session: str | None) -> ReviewBatch | None:
    now = time.time()
    with transaction() as db:
        db.execute("""UPDATE codex_review_jobs SET phase='uncertain'
                      WHERE phase='publishing' AND until<=?""", (now,))
        row = db.execute("""SELECT t.workspace,t.session_id,MAX(t.seq),COUNT(t.seq)
                          FROM codex_review_turns t LEFT JOIN codex_review_jobs j
                            ON t.workspace=j.workspace AND t.session_id=j.session_id
                          WHERE t.reviewed=0 AND (? IS NULL OR t.session_id=?)
                            AND (j.phase IS NULL OR (j.phase IN ('model','retry') AND j.until<=?))
                          GROUP BY t.workspace,t.session_id HAVING COUNT(t.seq)>=?
                          ORDER BY MIN(t.seq) LIMIT 1""", (only_session, only_session, now, interval)).fetchone()
        if not row:
            return None
        workspace, session, through, count = row
        token = uuid.uuid4().hex
        db.execute("""INSERT OR REPLACE INTO codex_review_jobs
                      (workspace,session_id,token,phase,until,through_seq) VALUES (?,?,?,'model',?,?)""",
                   (workspace, session, token, now + LEASE_SECONDS, through))
        samples = db.execute("""SELECT user_text,reply_text FROM codex_review_turns
                                WHERE workspace=? AND session_id=? AND reviewed=0 AND seq<=?
                                  AND user_text IS NOT NULL ORDER BY seq DESC LIMIT 100""",
                             (workspace, session, through)).fetchall()
        return ReviewBatch((workspace, session), token, through, count, samples)


def transition(scope, token, before, after, delay=0, *, require_live: bool = False) -> bool:
    with transaction() as db:
        now = time.time()
        return db.execute("""UPDATE codex_review_jobs SET phase=?,until=?
                             WHERE workspace=? AND session_id=? AND token=? AND phase=?
                               AND (NOT ? OR until>?)""",
                          (after, now + delay, *scope, token, before, require_live, now)).rowcount == 1


def live(scope, token: str, phase: str) -> bool:
    with get_conn(timeout=0.25) as db:
        row = db.execute("""SELECT 1 FROM codex_review_jobs
                            WHERE workspace=? AND session_id=? AND token=? AND phase=? AND until>?""",
                         (*scope, token, phase, time.time())).fetchone()
        return row is not None


def retire_turns(db, scope, through: int) -> int:
    return db.execute("""UPDATE codex_review_turns SET reviewed=1,user_text=NULL,reply_text=NULL
                         WHERE workspace=? AND session_id=? AND reviewed=0 AND seq<=?""",
                      (*scope, through)).rowcount


def finish(scope, token: str, through: int, *, phase: str, require_live: bool = False) -> bool:
    with transaction() as db:
        deleted = db.execute("""DELETE FROM codex_review_jobs
                             WHERE workspace=? AND session_id=? AND token=? AND phase=?
                               AND (NOT ? OR until>?)""",
                             (*scope, token, phase, require_live, time.time())).rowcount
        if deleted:
            retire_turns(db, scope, through)
    return deleted == 1
