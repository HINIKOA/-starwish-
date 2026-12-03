"""Read and acknowledge ambiguous Codex review jobs without replaying them."""
from __future__ import annotations

import logging
import sqlite3
import time
from collections import Counter

from .. import config
from ..db import log_event
from . import codex_review_store as store, skills

_AMBIGUOUS = "(phase='uncertain' OR (phase='publishing' AND until<=?))"
log = logging.getLogger("starwish.evolve")


def status() -> dict:
    result = {"pending_turns": 0, "reviewed_turns": 0, "running": 0, "retry": 0, "uncertain": 0}
    if not config.DB_PATH.is_file():
        return result
    try:
        with store.read_snapshot(timeout=0.15) as db:
            _load_counts(db, result)
    except sqlite3.OperationalError:
        result["unavailable"] = True
    return result


def _load_counts(db, result: dict) -> None:
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('codex_review_turns','codex_review_jobs')"
    )}
    if "codex_review_turns" in tables:
        for completed, count in db.execute("SELECT reviewed,COUNT(*) FROM codex_review_turns GROUP BY reviewed"):
            result["reviewed_turns" if completed else "pending_turns"] = count
    if "codex_review_jobs" in tables:
        now = time.time()
        running, retry, uncertain = db.execute(f"""SELECT
            COUNT(CASE WHEN phase IN ('model','publishing') AND until>? THEN 1 END),
            COUNT(CASE WHEN phase='retry' THEN 1 END),
            COUNT(CASE WHEN {_AMBIGUOUS} THEN 1 END) FROM codex_review_jobs""", (now, now)).fetchone()
        result.update(running=running, retry=retry, uncertain=uncertain)


def _recoverable(db, now: float, token: str | None = None):
    columns = {row[1] for row in db.execute("PRAGMA table_info(codex_review_jobs)")}
    if not columns:
        return ()
    stored = "j.through_seq" if "through_seq" in columns else "NULL"
    return db.execute(f"""SELECT j.workspace,j.session_id,j.token,{stored} IS NULL,
                           COALESCE({stored}, (SELECT COALESCE(MAX(seq),0) FROM codex_review_turns t
                                               WHERE t.workspace=j.workspace AND t.session_id=j.session_id
                                                 AND t.reviewed=0))
                          FROM codex_review_jobs j WHERE {_AMBIGUOUS}
                            AND (? IS NULL OR j.token=?) ORDER BY j.workspace,j.session_id""", (now, token, token))


def recoveries() -> list[dict]:
    if not config.DB_PATH.is_file():
        return []
    pending = Counter(batch for rec in skills.list_pending() if isinstance(batch := rec.get("review_batch"), str))
    with store.read_snapshot() as db:
        return [{"workspace": w, "session_id": s, "batch": token, "legacy": bool(legacy),
                 "through": through, "pending": pending[token]}
                for w, s, token, legacy, through in _recoverable(db, time.time())]


def acknowledge(token: str, through: int) -> int:
    with skills._pending_lock(), store.transaction() as db:
        job = next(iter(_recoverable(db, time.time(), token)), None)
        if job is None:
            raise KeyError(token)
        workspace, session, _, _, current = job
        if through != current:
            raise ValueError("待核对范围已变化，请刷新后重新确认")
        count = store.retire_turns(db, (workspace, session), current)
        db.execute("DELETE FROM codex_review_jobs WHERE workspace=? AND session_id=? AND token=?",
                   (workspace, session, token))
    try:
        log_event("codex_review_acknowledged", review_batch=token, closed_turns=count)
    except OSError:
        log.warning("Could not write audit event for an already acknowledged Codex review")
    return count
