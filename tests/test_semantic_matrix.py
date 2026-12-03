from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from app import db, semantic
from app.semantic_matrix import MatrixCache


class SemanticMatrixTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="starwish-matrix-")
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "soul.db"
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.executescript(db.SCHEMA)
        self.conn.execute("ALTER TABLE stars ADD COLUMN fused_into INTEGER")
        db._init_semantic_revision(self.conn)
        self.conn.executemany("INSERT INTO stars(id,content,created_at) VALUES (?, 'test', 0)", [(1,), (2,)])
        self.conn.executemany("INSERT INTO embeddings VALUES (?, 'fixture', ?)",
                              [(1, self.vector(1, 0).tobytes()), (2, self.vector(0.8, 0.6).tobytes())])
        self.conn.commit()
        self.cache = MatrixCache()
        self.query = self.vector(1, 0)

    @staticmethod
    def vector(x, y):
        return np.array([x, y], dtype="float32")

    def ids(self):
        return [sid for sid, _ in self.cache.nearest(self.conn, "fixture", self.query, 10)]

    def test_reuses_matrix_until_another_connection_writes_vectors(self):
        with patch.object(self.cache, "_load", wraps=self.cache._load) as load:
            self.assertEqual(self.ids(), [1, 2])
            self.conn.execute("UPDATE stars SET recall_count=1 WHERE id=1")
            self.conn.commit()
            self.assertEqual(self.ids(), [1, 2])
            self.assertEqual(load.call_count, 1)
            writer = sqlite3.connect(self.path)
            try:
                with writer:
                    writer.execute("UPDATE embeddings SET vec=? WHERE star_id=1",
                                   (self.vector(0, 1).tobytes(),))
            finally:
                writer.close()
            self.assertEqual(self.ids(), [2, 1])
            self.assertEqual(load.call_count, 2)

    def test_active_membership_invalidates_cache(self):
        self.assertEqual(self.ids(), [1, 2])
        with self.conn:
            self.conn.execute("UPDATE stars SET fused_into=2 WHERE id=1")
        self.assertEqual(self.ids(), [2])
        with self.conn:
            self.conn.execute("UPDATE stars SET fused_into=NULL WHERE id=1")
            self.conn.execute("UPDATE stars SET deleted_at=1 WHERE id=2")
        self.assertEqual(self.ids(), [1])
        with self.conn:
            self.conn.execute("UPDATE stars SET deleted_at=NULL WHERE id=2")
        self.assertEqual(self.ids(), [1, 2])

    def test_oversize_matrix_keeps_exact_results_without_retaining_it(self):
        expected = self.cache.nearest(self.conn, "fixture", self.query, 1)
        tiny = MatrixCache(max_bytes=8)
        self.assertEqual(tiny.nearest(self.conn, "fixture", self.query, 1), expected)
        self.assertIsNone(tiny._matrix)
        with patch.object(tiny, "_load", side_effect=AssertionError("same revision retried cache allocation")):
            self.assertEqual(tiny.nearest(self.conn, "fixture", self.query, 1), expected)

    def test_scoped_search_never_consults_the_unscoped_cache(self):
        with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
              patch.object(semantic, "embed", return_value=[self.query]),
              patch.object(semantic, "min_sim", return_value=0.5),
              patch.object(semantic._matrix_cache, "nearest", side_effect=AssertionError("cache bypassed scope"))):
            hits = semantic.search(self.conn, "query", {}, limit=1, scope_ids={2}, local_only=True, cache_matrix=True)
            self.assertEqual(list(hits), [2])
