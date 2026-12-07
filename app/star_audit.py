"""Transactional outbox for audited SQLite mutations."""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from contextlib import contextmanager

from . import config, db, events_io
from .file_mutex import file_mutex
from .snapshot_guard import soul_guard

log = logging.getLogger(__name__)


def enqueue(conn: sqlite3.Connection, sid: int, event: dict) -> str:
    operation = uuid.uuid4().hex
    conn.execute("INSERT INTO star_add_audit(operation_id,star_id,payload) VALUES (?,?,?)",
                 (operation, sid, json.dumps(event, ensure_ascii=False)))
    return operation


@contextmanager
def transaction():
    with db.get_conn() as conn:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def record(conn: sqlite3.Connection, event_type: str, *, id: int, **data) -> str:
    return enqueue(conn, id, db.event_record(event_type, id=id, **data))


def record_event(conn: sqlite3.Connection, event_type: str, **data) -> str:
    # The legacy star_id column uses negative IDs for proposals and zero for batch summaries.
    if event_type in ("star_add", "star_merge"):
        subject = data["id"]
    elif event_type in ("proposal_create", "proposal_reject"):
        subject = -data["id"]
    else:
        subject = 0
    return enqueue(conn, subject, db.event_record(event_type, **data))


def record_batch(conn: sqlite3.Connection, events: list[tuple[str, dict]]) -> str | None:
    operation = None
    for event_type, data in events:
        operation = record_event(conn, event_type, **data)
    return operation


def pending_for(conn: sqlite3.Connection, sid: int) -> str | None:
    row = conn.execute("SELECT operation_id FROM star_add_audit WHERE star_id=? ORDER BY seq DESC LIMIT 1",
                       (sid,)).fetchone()
    return row["operation_id"] if row else None


def _claim(limit: int) -> sqlite3.Row | None:
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT seq,operation_id,payload,attempted FROM star_add_audit WHERE seq<=? ORDER BY seq LIMIT 1",
            (limit,),
        ).fetchone()
        if row is not None and not row["attempted"]:
            # Commit the ambiguous state before touching the separate JSONL file.
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("UPDATE star_add_audit SET attempted=1 WHERE seq=?", (row["seq"],))
    return row


def _acknowledge(seq: int) -> None:
    with db.get_conn() as conn:
        conn.execute("DELETE FROM star_add_audit WHERE seq=?", (seq,))


def recover_pending(operation: str | None = None) -> bool:
    """Deliver up to one accepted operation, or the pending backlog at startup."""
    try:
        with soul_guard(), file_mutex(config.SOUL_DIR / ".star-add-audit.lock"):
            with db.get_conn() as conn:
                if operation is None:
                    limit = conn.execute("SELECT MAX(seq) FROM star_add_audit").fetchone()[0]
                else:
                    row = conn.execute("SELECT seq FROM star_add_audit WHERE operation_id=?", (operation,)).fetchone()
                    limit = row["seq"] if row else None
            if limit is None:
                return True
            while (row := _claim(limit)) is not None:
                event = json.loads(row["payload"])
                append = events_io.append_unique_event if row["attempted"] else events_io.append_fresh_event
                append(config.EVENTS_PATH, event, row["operation_id"])
                _acknowledge(row["seq"])
        return True
    except (OSError, sqlite3.Error, ValueError) as exc:
        log.warning("Star audit delivery pending (%s)", type(exc).__name__)
        return False


def finish(result: dict, operation: str | None) -> dict:
    if operation is not None and not recover_pending(operation):
        return {**result, "audit_pending": True, "audit_operation_id": operation}
    return result
