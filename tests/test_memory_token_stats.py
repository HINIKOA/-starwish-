import sqlite3
import unittest
from unittest.mock import patch

from app import db


class MemoryTokenStatsTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(db.SCHEMA)
        self.conn.execute("ALTER TABLE stars ADD COLUMN fused_into INTEGER")

    def total(self):
        self.conn.commit()
        with self.conn:
            return db.active_memory_tokens(self.conn)

    def add(self, content, deleted_at=None, fused_into=None):
        return self.conn.execute(
            "INSERT INTO stars(content, created_at, deleted_at, fused_into) VALUES (?, 0, ?, ?)",
            (content, deleted_at, fused_into),
        ).lastrowid

    def test_old_database_backfill_excludes_hidden_and_absorbed_rows(self):
        current = self.add("中文 English")
        self.add("隐藏", deleted_at=1)
        self.add("已融合", fused_into=current)
        self.conn.commit()
        db._init_memory_tokens(self.conn)
        expected = db.estimate_tokens("中文 English")
        self.assertEqual(self.total(), expected)
        db._init_memory_tokens(self.conn)
        with patch.object(db, "estimate_tokens", side_effect=AssertionError("unexpected recount")):
            self.assertEqual(self.total(), expected)

    def test_changes_only_recount_affected_active_bodies(self):
        db._init_memory_tokens(self.conn)
        first = self.add("星愿")
        second = self.add("第二条")
        self.assertEqual(self.total(), 5)
        self.conn.execute("UPDATE stars SET content='修改后的记忆' WHERE id=?", (first,))
        self.conn.execute("UPDATE stars SET summary='摘要不计入' WHERE id=?", (second,))
        with patch.object(db, "estimate_tokens", wraps=db.estimate_tokens) as estimate:
            self.assertEqual(self.total(), 9)
            estimate.assert_called_once_with("修改后的记忆")
        merged = self.add("合并后的内容")
        self.conn.execute("UPDATE stars SET fused_into=? WHERE id IN (?, ?)", (merged, first, second))
        self.assertEqual(self.total(), 6)
        self.conn.execute("UPDATE stars SET fused_into=NULL WHERE id IN (?, ?)", (first, second))
        self.conn.execute("UPDATE stars SET deleted_at=1 WHERE id=?", (merged,))
        self.assertEqual(self.total(), 9)
        self.conn.execute("DELETE FROM stars WHERE id=?", (second,))
        self.assertEqual(self.total(), 6)

    def test_rollback_preserves_cached_total(self):
        db._init_memory_tokens(self.conn)
        sid = self.add("一颗星")
        self.assertEqual(self.total(), 3)
        self.conn.execute("UPDATE stars SET content='不会被保存' WHERE id=?", (sid,))
        self.conn.rollback()
        with patch.object(db, "estimate_tokens", side_effect=AssertionError("unexpected recount")):
            self.assertEqual(self.total(), 3)
