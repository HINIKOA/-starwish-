"""Bounded exact search over unscoped local embeddings."""
from __future__ import annotations

import sqlite3
import threading

_FROM_ACTIVE = (
    " FROM embeddings e JOIN stars s ON s.id=e.star_id"
    " WHERE s.deleted_at IS NULL AND s.fused_into IS NULL AND e.model=? AND length(e.vec)=?"
)
_READ_ACTIVE = "SELECT e.star_id, e.vec" + _FROM_ACTIVE + " ORDER BY e.star_id"
_BATCH_ROWS = 256


def _stamp(conn):
    try:
        row = conn.execute("SELECT stamp FROM semantic_revision WHERE singleton=1").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: semantic_revision" not in str(exc):
            raise
        return None
    return row[0] if row else None


def _top(ids, matrix, query, limit):
    import numpy as np

    if not len(ids):
        return []
    scores = matrix @ query
    keep = np.flatnonzero(np.isfinite(scores))
    keep = keep[np.lexsort((ids[keep], -scores[keep]))[:limit]]
    return [(int(ids[i]), float(scores[i])) for i in keep]


def _stream(conn, model, query, limit):
    import numpy as np

    cursor = conn.execute(_READ_ACTIVE, (model, query.size * 4))
    best = []
    while rows := cursor.fetchmany(_BATCH_ROWS):
        ids = np.fromiter((sid for sid, _ in rows), dtype="int64", count=len(rows))
        matrix = np.stack([np.frombuffer(vec, dtype="float32") for _, vec in rows])
        best = sorted(best + _top(ids, matrix, query, limit), key=lambda pair: (-pair[1], pair[0]))[:limit]
    return best


class MatrixCache:
    def __init__(self, max_bytes=32 * 1024 * 1024):
        self._limit = max_bytes
        self._lock = threading.Lock()
        self._key = None
        self._matrix = None

    def clear(self):
        with self._lock:
            self._key = None
            self._matrix = None

    def _load(self, conn, model, dimension):
        import numpy as np

        params = model, dimension * 4
        count = conn.execute("SELECT COUNT(*)" + _FROM_ACTIVE, params).fetchone()[0]
        if count * (dimension * 4 + 8) > self._limit:
            return None
        ids = np.empty(count, dtype="int64")
        matrix = np.empty((count, dimension), dtype="float32")
        filled = 0
        for sid, vec in conn.execute(_READ_ACTIVE, params):
            if filled == count:
                return None
            ids[filled] = sid
            matrix[filled] = np.frombuffer(vec, dtype="float32")
            filled += 1
        return (ids, matrix) if filled == count else None

    def nearest(self, conn, model, query, limit):
        # Each app request has a fresh SQLite connection, so PRAGMA data_version cannot be
        # compared across requests. The persisted random stamp follows the database itself.
        for _ in range(2):
            stamp = _stamp(conn)
            if stamp is None:
                break
            key = (stamp, model, query.size)
            with self._lock:
                if key != self._key:
                    loaded = self._load(conn, model, query.size)
                    if _stamp(conn) != stamp:
                        continue
                    self._key, self._matrix = key, loaded
                snapshot = self._matrix
            ranked = _top(*snapshot, query, limit) if snapshot is not None else _stream(conn, model, query, limit)
            if _stamp(conn) == stamp:
                return ranked
        return _stream(conn, model, query, limit)
