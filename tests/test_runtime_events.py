import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, core, db, events_io
from app.core import history


class RuntimeEventsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="starwish-event-tail-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        paths = patch.multiple(
            config, SOUL_DIR=root, DB_PATH=root / "soul.db", CONFIG_PATH=root / "config.json",
            STATE_PATH=root / "state.json", EVENTS_PATH=root / "events.jsonl",
            CORE_JSON=root / "core.json", CORE_MD=root / "core.md",
            ARCHIVE_DIR=root / "archive", SNAPSHOT_DIR=root / "snapshots",
        )
        paths.start()
        self.addCleanup(paths.stop)

    def test_large_tail_reads_only_last_block(self):
        data = (b'{"type":"older","x":"xxxxxxxxxxxxxxxx"}\n' * 120_000
                + b'{"type":"previous"}\n{"type":"latest"}\n')

        class CountReads(io.BytesIO):
            read_bytes = 0

            def read(self, size=-1):
                result = super().read(size)
                self.read_bytes += len(result)
                return result

        stream = CountReads(data)
        with patch.object(Path, "open", return_value=stream):
            self.assertEqual(db.read_events(2), [{"type": "latest"}, {"type": "previous"}])
        self.assertLessEqual(stream.read_bytes, 64 << 10)

    def test_record_crosses_chunks_and_hard_limit_drops_partial_record(self):
        large = {"type": "large", "text": "x" * 140_000}
        config.EVENTS_PATH.write_bytes(
            (json.dumps(large) + '\n{"type":"small"}\n{"torn":').encode()
        )
        self.assertEqual(db.read_events(3), [{"type": "small"}, large])
        self.assertEqual(events_io.read_tail_events(config.EVENTS_PATH, 3, max_bytes=60), [{"type": "small"}])
        self.assertEqual(db.read_events(0), [])

    def test_history_reads_only_new_tail_and_detects_replacement(self):
        log = config.EVENTS_PATH
        log.write_bytes(b'{"type":"older"}\n' * 50_000)
        core.set_section("identity", "first", confirm=True)
        parse = history._parse_core_event
        with patch.object(history, "_parse_core_event", wraps=parse) as scan:
            entries = history.list_history()
            self.assertEqual(entries[0]["rev"], 1)
            cold_count = scan.call_count
            self.assertGreater(cold_count, 50_000)
            entries[0]["after"]["identity"] = "caller mutation"
            self.assertEqual(history.list_history()[0]["after"]["identity"], "first")
            self.assertEqual(scan.call_count, cold_count)
            core.set_section("identity", "second", confirm=True)
            self.assertEqual(history.list_history()[0]["rev"], 2)
            self.assertEqual(scan.call_count, cold_count + 1)
            with patch.object(history, "_iter_raw", wraps=history._iter_raw) as read:
                self.assertTrue(core.undo_last()["applied"])
                self.assertEqual(read.call_count, 1)
            self.assertEqual(history.list_history()[0]["target_rev"], 2)

        replacement = log.with_suffix(".new")
        replacement.write_text('{"type":"core_edit","section":"identity","new":"restored"}\n', encoding="utf8")
        replacement.replace(log)
        self.assertEqual(history.all_entries()[0]["legacy_no"], 1)
        self.assertEqual(len(history.all_entries()), 1)

    def test_complete_tailless_event_is_not_duplicated_on_append(self):
        config.EVENTS_PATH.write_bytes(b'{"type":"core_edit","section":"identity","new":"legacy"}')
        self.assertEqual(len(history.all_entries()), 1)
        db.log_event("fixture")
        self.assertEqual(len(history.all_entries()), 1)

    def test_ordinary_event_flushes_file_and_directory(self):
        with patch.object(events_io.os, "fsync", wraps=events_io.os.fsync) as fsync, \
                patch.object(events_io, "sync_directory", wraps=events_io.sync_directory) as directory:
            db.log_event("fixture")
        self.assertGreaterEqual(fsync.call_count, 1)
        directory.assert_called_once_with(config.EVENTS_PATH.parent)
        self.assertEqual(db.read_events(1)[0]["type"], "fixture")
