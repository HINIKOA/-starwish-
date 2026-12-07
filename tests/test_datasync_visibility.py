import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, datasync, db, fusion, stars


def soul(root):
    return patch.multiple(
        config, SOUL_DIR=root, DB_PATH=root / "soul.db",
        CONFIG_PATH=root / "config.json", STATE_PATH=root / "state.json",
        EVENTS_PATH=root / "events.jsonl", ARCHIVE_DIR=root / "archive",
        SNAPSHOT_DIR=root / "snapshots",
    )


class DeltaVisibilityTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="starwish-delta-")
        self.addCleanup(folder.cleanup)
        network = patch.object(socket.socket, "connect", side_effect=AssertionError("network not allowed"))
        network.start()
        self.addCleanup(network.stop)
        self.left, self.right = (Path(folder.name) / side for side in ("left", "right"))
        for root in (self.left, self.right):
            root.mkdir()
            (root / "config.json").write_text(json.dumps({"memory": {"semantic": False}}), encoding="utf8")

    def import_rows(self, delta):
        with soul(self.right):
            result = datasync.import_delta(json.loads(json.dumps(delta)))
            with db.get_conn() as conn:
                rows = conn.execute("SELECT content, deleted_at FROM stars").fetchall()
        return result, {r["content"]: r["deleted_at"] for r in rows}

    def test_restore_after_hidden_watermark_with_fixed_clock(self):
        with soul(self.left), patch("app.stars.time.time", return_value=1767225600.0):
            sid = stars.add_star("restore fixture", classify=False)["id"]
            stars.soft_delete(sid)
            hidden = datasync.export_delta()
            stars.soft_delete(sid, restore=True)
            visible = datasync.export_delta(hidden["until"])
            stars.soft_delete(sid, restore=True)
            self.assertFalse(datasync.export_delta(visible["until"])["stars"])
        self.assertGreater(visible["until"], hidden["until"])
        _, rows = self.import_rows(hidden)
        self.assertIsNotNone(rows["restore fixture"])
        result, rows = self.import_rows(visible)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(rows, {"restore fixture": None})
        for stale in (visible, hidden):
            result, rows = self.import_rows(stale)
            self.assertEqual((result["added"], result["updated"]), (0, 0))
            self.assertEqual(rows, {"restore fixture": None})

    def test_unfuse_after_parent_watermark_with_clock_rollback(self):
        with soul(self.left), patch("app.fusion.time.time", return_value=1767225700.0) as clock:
            members = [stars.add_star(name, classify=False)["id"] for name in ("left member", "right member")]
            parent = fusion.fuse(members, use_llm=False)
            packed = datasync.export_delta()
            self.assertEqual(len(packed["stars"]), 1)
            clock.return_value -= 60
            fusion.unfuse(parent["id"])
            delta = datasync.export_delta(packed["until"])
        self.assertGreater(delta["until"], packed["until"])
        self.assertEqual(len(delta["stars"]), 3)
        self.import_rows(packed)
        result, rows = self.import_rows(delta)
        self.assertEqual((result["added"], result["updated"]), (2, 1))
        parent_content = packed["stars"][0]["content"]
        self.assertIsNotNone(rows[parent_content])
        self.assertIsNone(rows["left member"])
        self.assertIsNone(rows["right member"])
        result, repeated = self.import_rows(delta)
        self.assertEqual((result["added"], result["updated"]), (0, 0))
        self.assertEqual(repeated, rows)

    def test_equal_clock_transitions_between_exports_on_two_stars(self):
        with soul(self.left), patch("app.stars.time.time", return_value=1767225800.0):
            a = stars.add_star("first fixture", classify=False)["id"]
            b = stars.add_star("second fixture", classify=False)["id"]
            stars.soft_delete(a)
            stars.soft_delete(b)
            hidden = datasync.export_delta()
            stars.soft_delete(a, restore=True)
            first = datasync.export_delta(hidden["until"])
            stars.soft_delete(b, restore=True)
            second = datasync.export_delta(first["until"])
        self.assertGreater(second["until"], first["until"])
        self.import_rows(hidden)
        self.import_rows(first)
        _, rows = self.import_rows(second)
        self.assertEqual(rows, {"first fixture": None, "second fixture": None})
