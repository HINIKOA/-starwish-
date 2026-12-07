import json
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, core, datasync, db, events_io, fusion, maintenance, organize, star_audit, stars
from app.core import proposals, store


class AuditDeliveryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="starwish-audit-test-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        paths = patch.multiple(
            config, SOUL_DIR=root, DB_PATH=root / "soul.db",
            CONFIG_PATH=root / "config.json", CORE_JSON=root / "core.json", CORE_MD=root / "core.md",
            STATE_PATH=root / "state.json", EVENTS_PATH=root / "events.jsonl",
            ARCHIVE_DIR=root / "archive", SNAPSHOT_DIR=root / "snapshots",
        )
        paths.start()
        self.addCleanup(paths.stop)
        network = patch.object(socket.socket, "connect", side_effect=AssertionError("network not allowed"))
        network.start()
        self.addCleanup(network.stop)
        config.update_config({"memory": {"semantic": False, "fuse_auto": False},
                              "embed": {"auto_download": False}})

    def events(self, event_type):
        return [e for e in db.read_events(limit=20) if e["type"] == event_type]

    def star_counts(self):
        with db.get_conn() as conn:
            return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("stars", "star_add_audit"))

    def test_ordinary_add_rolls_back_if_audit_enqueue_fails(self):
        real = star_audit.enqueue

        def fail_after_enqueue(*args):
            real(*args)
            raise sqlite3.OperationalError("synthetic enqueue failure")

        with patch.object(star_audit, "enqueue", side_effect=fail_after_enqueue):
            with self.assertRaises(sqlite3.OperationalError):
                stars.add_star("uncommitted star", classify=False)
        self.assertEqual(self.star_counts(), (0, 0))
        self.assertEqual(self.events("star_add"), [])

    def test_star_retry_returns_same_intent_until_recovery(self):
        with patch.object(events_io, "_append", side_effect=PermissionError("audit temporarily unavailable")):
            first = stars.add_star("committed star", classify=False)
            retry = stars.add_star("committed star", classify=False)
        self.assertTrue(first["audit_pending"])
        self.assertTrue(retry["duplicate"] and retry["audit_pending"])
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["audit_operation_id"], first["audit_operation_id"])
        self.assertEqual(self.star_counts(), (1, 1))
        self.assertTrue(star_audit.recover_pending())
        self.assertTrue(star_audit.recover_pending())
        self.assertEqual(self.star_counts(), (1, 0))
        self.assertEqual([e["operation_id"] for e in self.events("star_add")],
                         [first["audit_operation_id"]])

    def test_caller_owned_transaction_retains_its_own_emitter(self):
        buffered = []
        with self.assertRaisesRegex(RuntimeError, "caller rollback"):
            with db.get_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                stars.add_star("caller-owned star", conn=conn, classify=False,
                               emit=lambda name, **event: buffered.append((name, event["content"])))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM star_add_audit").fetchone()[0], 0)
                raise RuntimeError("caller rollback")
        self.assertEqual(buffered, [("star_add", "caller-owned star")])
        self.assertEqual(self.star_counts(), (0, 0))
        self.assertEqual(self.events("star_add"), [])

    def test_multiple_star_mutations_recover_in_commit_order(self):
        one = stars.add_star("first audit record", classify=False)["id"]
        two = stars.add_star("second unrelated audit record", classify=False)["id"]
        with patch.object(events_io, "_append", side_effect=PermissionError("audit temporarily unavailable")):
            results = [stars.update_star(one, summary="updated summary"),
                       stars.adjust_boost(one, 1.5), stars.soft_delete(one), stars.soft_delete(one, restore=True)]
            with db.get_conn() as conn:
                target = conn.execute("SELECT * FROM stars WHERE id=?", (one,)).fetchone()
            with patch.object(stars, "find_near_duplicate", return_value=target):
                results.append(stars.add_star("additional fixture fact", classify=False, merge_near=True))
            merged = fusion.fuse([one, two], use_llm=False)
            results.extend((merged, fusion.unfuse(merged["id"])))
        self.assertTrue(all(row["audit_pending"] for row in results))
        ids = [row["audit_operation_id"] for row in results]
        self.assertEqual(len(set(ids)), 7)
        self.assertTrue(star_audit.recover_pending())
        self.assertTrue(star_audit.recover_pending())
        events = [e for e in reversed(db.read_events(limit=20)) if e.get("operation_id") in ids]
        self.assertEqual([e["operation_id"] for e in events], ids)
        self.assertEqual([e["type"] for e in events],
                         ["star_edit", "star_brighten", "star_soft_delete", "star_restore",
                          "star_merge", "star_fuse", "star_unfuse"])
        self.assertEqual(self.star_counts()[1], 0)

    def test_proposal_lifecycle_and_delta_batch_recover_audit(self):
        delta = {"format": "starwish-delta-1", "stars": [],
                 "core": {"rev": 10, "sections": {"preferences": "Synthetic sync preference"}}}
        with patch.object(events_io, "_append", side_effect=PermissionError("audit temporarily unavailable")):
            proposed = core.create_proposal("preferences", "Synthetic owner request")
            retry = core.create_proposal("preferences", "Synthetic owner request")
            rejected = core.decide_proposal(proposed["id"], approve=False, confirm=False)
            imported = datasync.import_delta(delta)
        self.assertEqual(retry["audit_operation_id"], proposed["audit_operation_id"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertTrue(rejected["audit_pending"])
        self.assertEqual(imported["core"], "proposed")
        self.assertTrue(imported["audit_pending"])
        self.assertEqual(self.star_counts(), (0, 4))
        self.assertTrue(star_audit.recover_pending())
        self.assertTrue(star_audit.recover_pending())
        self.assertEqual(len(self.events("proposal_create")), 2)
        self.assertEqual(len(self.events("proposal_reject")), 1)
        self.assertEqual(len(self.events("sync_import")), 1)

    def test_metadata_changes_keep_audit_and_advance_delta(self):
        manual = stars.add_star("Synthetic manual category", classify=False)["id"]
        stars.add_star("Synthetic categorized record", tags=["Reading"], classify=False)
        cursor = datasync.export_delta()["until"]
        with patch.object(events_io, "_append", side_effect=PermissionError("audit temporarily unavailable")):
            self.assertTrue(organize.set_category(manual, "Hobbies", "Board games")["audit_pending"])
            result = organize.organize(use_llm=False, fuse=False)
        self.assertTrue(result["audit_pending"])
        self.assertEqual(result["assigned"], 1)
        changed = datasync.export_delta(cursor)["stars"]
        self.assertEqual({row["content"]: row["cat_major"] for row in changed},
                         {"Synthetic manual category": "Hobbies", "Synthetic categorized record": "Reading"})
        self.assertTrue(star_audit.recover_pending())
        self.assertTrue(star_audit.recover_pending())
        self.assertEqual(len(self.events("star_category")), 2)
        self.assertEqual(len(self.events("organize")), 1)

    def test_archive_chunk_commits_audit_with_its_receipt(self):
        ref = ("archive/fixture.jsonl", 0, 1, "synthetic-receipt")
        messages = [{"session": "audit-fixture", "t": 1000}]
        extracted = [{"content": "Synthetic archived record"}]
        core_changes = [{"section": "owner", "content": "Synthetic archived proposal"}]
        with patch.object(star_audit, "record_batch", side_effect=sqlite3.OperationalError("outbox unavailable")):
            with self.assertRaises(sqlite3.OperationalError):
                maintenance._record_chunk(ref, messages, None, extracted, core_changes)
        self.assertEqual(self.star_counts(), (0, 0))
        self.assertEqual(core.list_proposals("pending"), [])
        self.assertEqual(maintenance._record_chunk(ref, messages, None, extracted, core_changes), (1, 0, 1))
        self.assertIsNone(maintenance._record_chunk(ref, messages, None, extracted, core_changes))
        self.assertEqual(self.star_counts(), (1, 2))
        self.assertTrue(star_audit.recover_pending())
        self.assertEqual(len(self.events("star_add")), 1)
        self.assertEqual(len(self.events("proposal_create")), 1)

    def test_direct_core_intent_rollback_does_not_replace_core(self):
        write = proposals._persist_intent

        def fail_after_persist(*args):
            write(*args)
            raise sqlite3.OperationalError("synthetic intent failure")

        initial = core.load_core()
        with patch.object(proposals, "_persist_intent", side_effect=fail_after_persist):
            with self.assertRaises(sqlite3.OperationalError):
                core.set_section("preferences", "uncommitted core", confirm=True)
        self.assertEqual(core.load_core(), initial)
        self.assertEqual(self.events("core_change"), [])

    def test_core_conflict_retains_intent_without_overwriting(self):
        initial = core.load_core()
        with patch.object(proposals, "write_core", side_effect=OSError("main file unavailable")):
            with self.assertRaises(core.CoreEditPendingError) as accepted:
                core.set_section("preferences", "accepted edit", confirm=True)
        other = {**initial, "rev": 5}
        store.write_core(other)
        with self.assertRaises(core.CoreCorruptError):
            core.load_core()
        self.assertEqual(store._load_core(require_existing=True), other)
        self.assertEqual(self.events("core_change"), [])
        with db.get_conn() as conn:
            payload = json.loads(conn.execute("SELECT payload FROM core_decision_intent").fetchone()[0])
        self.assertEqual(payload["events"][0]["operation_id"], accepted.exception.operation_id)

    def test_lock_change_recovers_without_advancing_content_revision(self):
        before = core.load_core()["rev"]
        with patch.object(proposals, "append_fresh_event", side_effect=PermissionError("audit unavailable")):
            with self.assertRaises(core.CoreEditPendingError) as accepted:
                core.set_lock(True, confirm=True)
        self.assertTrue(core.load_core()["locked"])
        self.assertEqual(core.set_lock(True, confirm=True)["rev"], before)
        self.assertEqual([e["operation_id"] for e in self.events("core_lock")],
                         [accepted.exception.operation_id])

    def test_regular_writes_skip_historical_scan_and_keep_core_undo(self):
        config.EVENTS_PATH.write_bytes(b'{"type":"older","text":"' + b"x" * (4 * 1024 * 1024) + b'"}\n')
        with patch.object(events_io, "_append", wraps=events_io._append) as appended:
            add = stars.add_star("logged star", classify=False)
            edit = core.set_section("preferences", "logged core", confirm=True)
        self.assertFalse(add.get("audit_pending"))
        self.assertEqual(edit["rev"], 1)
        self.assertEqual(len(appended.call_args_list), 2)
        self.assertTrue(all(call.kwargs.get("check_existing") is False for call in appended.call_args_list))
        self.assertIsNotNone(core.history.find_entry(rev=1))
        self.assertTrue(core.undo_last()["applied"])
        self.assertEqual(core.sections_of(core.load_core())["preferences"], "")

    def test_untrusted_or_locked_edit_stays_a_proposal(self):
        self.assertTrue(core.owner_update({"preferences": "unauthorized text"}, source="fixture",
                                          authorized=False)["proposed"])
        core.set_lock(True, confirm=True)
        self.assertTrue(core.owner_update({"preferences": "locked text"}, source="fixture",
                                          authorized=True)["proposed"])
        self.assertEqual(core.sections_of(core.load_core())["preferences"], "")
        self.assertEqual(len(core.list_proposals("pending")), 2)
        self.assertEqual(self.events("core_change"), [])
