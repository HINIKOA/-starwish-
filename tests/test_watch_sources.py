import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.watch import adapters, notify, notify_inbox, notify_transport, opencode_watch, transcript_file
from app.watch.dsh_transcript import read_dsh_bytes
from app.watch.source_scope import SourceScope
from app.watch.transcript_notice import TranscriptNotice
from app.watch.transcript_scan import TranscriptScan
from app.watch.transcript_text import nested_text
from app.watch.turn_batch import TurnBatch
from app.watch.turn_stream import iso
from app.watch.turns import Turn
from app.watch.watch_notification import WatchNotification
from app.watch.watch_policy import WatchPolicy
from app.watch.watcher import Watcher
from app.watch.watch_threads import WatchThreads
from app.watch.work_queue import WatchWorkQueue


class WatchSourceTest(unittest.TestCase):
    def test_notify_failure_is_nonblocking_and_diagnostic_does_not_echo_payload(self):
        with (patch.object(notify, "send", side_effect=OSError("fixture private data")),
              self.assertLogs("starwish.watch.notify", level="WARNING") as logs):
            self.assertEqual(notify.main(["--notify", "codex", '{"message":"fixture private data"}']), 0)
        self.assertIn("OSError", logs.output[0])
        self.assertNotIn("fixture private data", logs.output[0])

    def test_compressed_dsh_read_distinguishes_unreadable_file_and_prefix(self):
        class DecodeError(Exception):
            pass

        reader = Mock()
        reader.__enter__ = Mock(return_value=reader)
        reader.__exit__ = Mock(return_value=False)
        decoder = Mock()
        decoder.stream_reader.return_value = reader
        module = SimpleNamespace(ZstdDecompressor=lambda: decoder, ZstdError=DecodeError)
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"zstandard": module}):
            path = Path(directory) / "session.jsonl.zstd"
            path.write_bytes(b"fixture")
            reader.read.side_effect = DecodeError
            self.assertIsNone(read_dsh_bytes(path))
            reader.read.side_effect = [b"{}\n", DecodeError]
            self.assertEqual(read_dsh_bytes(path), b"{}\n")
            reader.read.side_effect = [b""]
            self.assertEqual(read_dsh_bytes(path), b"")

    def test_timestamp_ignores_invalid_types_and_numeric_overflow(self):
        for invalid in (True, {"time": 1}, ["fixture"], 10**400):
            with self.subTest(invalid_type=type(invalid)):
                self.assertEqual(iso(invalid), "")
        self.assertEqual(iso("legacy"), "legacy")
        self.assertTrue(iso("2026-01-01T00:00:00Z"))

    def test_nested_transcript_excludes_typed_reasoning_and_keeps_visible_text(self):
        value = {"items": [{"type": "reasoning", "text": "Do not retain"},
                           {"type": "text", "text": "Visible"},
                           {"content": {"type": "redacted_thinking", "message": "Do not retain"}},
                           {"message": "Reply", "signature": {"content": "Do not retain"}}]}
        self.assertEqual(nested_text(value), "Visible\nReply")

    def test_workbuddy_ignores_nontext_objects_and_keeps_visible_text_and_safe_offset(self):
        rows = [
            {"type": "message", "role": "user", "content": {"type": "reasoning", "text": "hidden"},
             "session_id": ["wrong"], "cwd": {"wrong": True}},
            {"type": "message", "role": "user", "content": {"text": {"wrong": "not text"}}},
            {"type": "message", "role": "user", "content": {"content": [{"type": "input_text", "text": "Question"},
                                                                      "More detail"]}},
            {"type": "message", "role": "assistant", "content": {"type": "tool_result", "text": "not a response"}},
            {"type": "message", "role": "assistant", "content": {"content": [{"type": "output_text", "text": "Answer"},
                                                                           {"type": "text", "text": 23}]}},
            {"type": "message", "role": "user", "content": "Follow up"},
        ]
        encoded = [(json.dumps(row) + "\n").encode() for row in rows]
        base = 300
        turns, safe = adapters.parse("workbuddy", b"".join(encoded) + b'{"incomplete":', base, {},
                                     Path("visible.jsonl"))
        self.assertEqual(len(turns), 2)
        first, pending = turns
        self.assertEqual((first.session_id, first.cwd, first.user_text, first.assistant_text),
                         ("visible", "", "Question\nMore detail", "Answer"))
        self.assertTrue(first.turn_complete)
        self.assertFalse(pending.turn_complete)
        self.assertEqual(safe, base + sum(len(line) for line in encoded[:-1]))

    def test_discovery_rejects_directory_database_and_accepts_another_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wrong = root / "not-a-database.db"
            wrong.mkdir()
            good = root / "regular.db"
            good.write_bytes(b"fixture")
            ccfg = {"path": f"{wrong};{root / 'missing.db'};{good}"}
            self.assertEqual([p for p, _, _ in adapters.discover("opencode", ccfg)], [good])
            self.assertIsNone(transcript_file.FileSnapshot.try_stat(wrong))
            with self.assertRaises(OSError):
                opencode_watch._signature(wrong)

    def test_codex_discovery_keeps_date_window_and_flat_rollouts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            today = date.today()
            paths = {}
            for offset in (-2, -1, 0, 1):
                stamp = today + timedelta(days=offset)
                file = root / f"{stamp:%Y}" / f"{stamp:%m}" / f"{stamp:%d}" / f"rollout-{offset}.jsonl"
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
                paths[offset] = file
            flat = root / "rollout-flat.jsonl"
            flat.touch()
            (root / "rollout-folder.jsonl").mkdir()
            files = [p for p, _, _ in adapters.discover("codex", {"path": str(root)}, hot_days=1)]
            self.assertEqual(files, [paths[-1], paths[0], paths[1], flat])

    def test_cold_codex_review_does_not_depend_on_normal_capture_offset(self):
        review = {"o": 20, "s": 20, "m": 10}
        cursor = {"c": "codex", "o": 0, "s": 40, "m": 11, "review": review}
        queue = Mock()
        scan = TranscriptScan(SimpleNamespace(files={"fixture": cursor}), queue)
        scope = SimpleNamespace(allows=lambda _: True)
        with patch.object(transcript_file.FileSnapshot, "try_stat") as stat:
            scan.poll("codex", 100, 20, 5, scope)
            queue.assert_called_once_with("codex_review", "fixture")
            queue.reset_mock()
            review.update(s=40, m=11, retry=102)
            scan.poll("codex", 101, 20, 5, scope)
            queue.assert_not_called()
            scan.poll("codex", 102, 20, 5, scope)
            queue.assert_called_once_with("codex_review", "fixture")
            queue.reset_mock()
            review.pop("retry")
            scan.poll("codex", 103, 20, 5, scope)
            queue.assert_not_called()
        stat.assert_not_called()

    def test_dsh_malformed_chunks_do_not_block_resume(self):
        def line(kind, data):
            return (json.dumps({"type": kind, "data": data}) + "\n").encode()

        path = Path("dsh-session/session.jsonl")
        prefix = line("session", {})
        pending = (line("user/message", {"text": "first", "reasoning": {"text": "hidden"}})
                   + line("text-chunks", [{"text": "wrong envelope"}])
                   + line("text-chunks", {"texts": 23})
                   + line("text-chunks", {"texts": [123, "answer", {"text": "wrong type"}]}))
        meta = {}
        turns, safe = adapters.parse("dsh", prefix + pending, 0, meta, path)
        self.assertEqual((turns[0].turn_complete, safe), (False, len(prefix)))

        end = line("assistant/turn-end", {"text": "not an answer"})
        tail = line("user/message", {"text": "next"})[:-1]
        turns, safe = adapters.parse("dsh", pending + end + tail, safe, meta, path)
        self.assertEqual(len(turns), 1)
        self.assertEqual((turns[0].user_text, turns[0].assistant_text), ("first", "answer"))
        self.assertTrue(turns[0].turn_complete)
        self.assertEqual(safe, len(prefix + pending + end))

    def test_failed_ephemeral_turn_reports_failure(self):
        turn = Turn("claude", user_text="A question for the capture fixture", turn_complete=True)
        status = {"turns": 0, "skipped": 0}
        batch = TurnBatch({}, {}, status=status, client_stats=lambda _: {}, save=Mock())
        with patch("app.watch.turn_report.jobs.start", return_value=1), \
             patch("app.watch.turn_report.jobs.finish") as audit, \
             patch("app.watch.turn_report.log_event"), \
             patch("app.watch.turn_batch.extract.process_turn", side_effect=OSError("fixture")):
            self.assertEqual(batch.run([turn], None, force=True, end_safe=None, on_done=None), 0)
        self.assertEqual(audit.call_args.args[:2], (1, "failed"))
        self.assertEqual(status["turns"], 0)

    def test_failed_checkpoint_does_not_leave_task_running(self):
        turn = Turn("claude", user_text="A completed question in this fixture", turn_complete=True, end=30)
        status = {"turns": 0, "skipped": 0}
        batch = TurnBatch({}, {}, status=status, client_stats=lambda _: {"turns": 0},
                          save=Mock(side_effect=OSError("fixture checkpoint")))
        cursor = {"o": 0, "f": 2}
        with patch("app.watch.turn_report.jobs.start", return_value=1), \
             patch("app.watch.turn_report.jobs.finish") as audit, \
             patch("app.watch.turn_batch.extract.process_turn", return_value={}):
            with self.assertRaises(OSError):
                batch.run([turn], cursor, force=True, end_safe=30, on_done=None)
        self.assertEqual(audit.call_args.args[:2], (1, "failed"))
        self.assertEqual(cursor, {"o": 0, "f": 2})

    def test_missing_dsh_decoder_retries_unchanged_cold_file_without_advancing(self):
        key = "session-fixture.jsonl.zstd"
        path = Path(key)
        cursor = {"c": "dsh", "o": 11, "s": 40, "m": 3, "meta": {"cwd": "fixture"}}
        snapshot = transcript_file.FileSnapshot(40, 3)
        state = SimpleNamespace(files={key: cursor}, save=Mock())
        enqueue = Mock()
        scan = TranscriptScan(state, enqueue)
        scope = SimpleNamespace(allows=lambda _: True)
        consume = Mock()
        with (patch.object(transcript_file.FileSnapshot, "read", return_value=None),
              patch("app.watch.transcript_file.time.time", return_value=100)):
            self.assertEqual(transcript_file.consume(path, snapshot, cursor, force=False, hint="",
                                                      only_session=None, process_turns=consume, save=state.save), 0)
        consume.assert_not_called()
        self.assertEqual((cursor["o"], cursor["s"], cursor["m"], cursor["read_retry"]), (11, 40, 3, 160))
        state.save.assert_called_once()
        with patch.object(transcript_file.FileSnapshot, "try_stat", return_value=snapshot):
            scan.poll("dsh", 159, 5, 1, scope)
            enqueue.assert_not_called()
            scan.poll("dsh", 160, 5, 1, scope)
        enqueue.assert_called_once_with("file", key)

        def finish(turns, cursor, **kwargs):
            kwargs["on_finish"]()
            return 0

        with (patch.object(transcript_file.FileSnapshot, "read", return_value=(b"", 11)),
              patch.object(adapters, "parse", return_value=([], 11))):
            transcript_file.consume(path, snapshot, cursor, force=False, hint="", only_session=None,
                                    process_turns=finish, save=state.save)
        self.assertNotIn("read_retry", cursor)

    def test_discovery_save_failure_keeps_first_scan_baseline_uncommitted(self):
        path = Path("baseline.jsonl")
        other = {"c": "codex"}
        state = SimpleNamespace(files={"existing": other}, clients={"codex": {"init": 1}},
                                save=Mock(side_effect=[PermissionError("fixture"), None]))
        scan = TranscriptScan(state, Mock())
        scope = SimpleNamespace(allows=lambda _: True)
        with patch.object(adapters, "discover", return_value=[(path, 90, 30)]):
            with self.assertRaises(PermissionError):
                scan.scan("claude", {}, {}, 100, scope)
            self.assertEqual(state.files, {"existing": other})
            self.assertNotIn("claude", state.clients)
            self.assertNotIn("claude", scan.last_rescan)
            self.assertEqual(scan.scan("claude", {}, {}, 101, scope), (1, 1))
        self.assertEqual(state.files[str(path)]["o"], 30)
        self.assertEqual(state.clients["claude"]["init"], 101)
        self.assertEqual(scan.last_rescan["claude"], 101)

    def test_notice_registration_failure_does_not_leave_an_uncommitted_cursor(self):
        state = SimpleNamespace(files={}, clients={}, save=Mock(side_effect=PermissionError("fixture")))
        scan = TranscriptScan(state, Mock())
        with self.assertRaises(PermissionError):
            scan.track_notice("claude", "fixture", 100)
        self.assertFalse(state.files)
        self.assertFalse(state.clients)

    def test_file_finalize_failure_preserves_last_turn_checkpoint(self):
        cursor = {"c": "claude", "o": 0, "p": True, "s": 0, "m": 0}
        path = Path("fixture.jsonl")
        snapshot = transcript_file.FileSnapshot(80, 100)
        save = Mock(side_effect=[None, OSError("fixture final checkpoint")])
        turn = Turn("claude", user_text="A complete source turn for the fixture", end=30, turn_complete=True)
        status = {"turns": 0, "skipped": 0}
        batch = TurnBatch({}, {}, status=status, client_stats=lambda _: {"turns": 0}, save=save)

        with patch.object(transcript_file.FileSnapshot, "read", return_value=(b"fixture", 0)), \
             patch.object(adapters, "parse", return_value=([turn], 80)), \
             patch("app.watch.turn_report.jobs.start", return_value=1), \
             patch("app.watch.turn_report.jobs.finish") as audit, \
             patch("app.watch.turn_batch.extract.process_turn", return_value={}):
            with self.assertRaises(OSError):
                transcript_file.consume(path, snapshot, cursor, force=False, hint="", only_session=None,
                                        process_turns=batch.run, save=save)
        self.assertEqual((cursor["o"], cursor["s"], cursor["m"], cursor["p"]), (30, 0, 0, True))
        self.assertEqual(audit.call_args.args[:2], (1, "failed"))
        self.assertIn("中断", audit.call_args.args[2])

    def test_non_codex_turn_is_not_filtered_by_codex_native_phase(self):
        turn = Turn("claude", user_text="A complete ordinary source turn", end=30, turn_complete=True,
                    native_phase="aborted")
        cursor = {"o": 0}
        batch = TurnBatch({}, {}, status={"turns": 0, "skipped": 0},
                          client_stats=lambda _: {"turns": 0}, save=Mock())
        with (patch("app.watch.turn_report.jobs.start", return_value=1),
              patch("app.watch.turn_report.jobs.finish"),
              patch("app.watch.turn_batch.codex_capture.enabled", return_value=True),
              patch("app.watch.turn_batch.extract.process_turn", return_value={}) as capture):
            self.assertEqual(batch.run([turn], cursor, force=False, end_safe=30, on_done=None), 1)
        capture.assert_called_once()
        self.assertEqual(cursor["o"], 30)

    def test_error_audit_failure_keeps_capture_retry_checkpoint(self):
        turn = Turn("claude", user_text="A complete turn for the retry fixture", end=30, turn_complete=True)
        cursor = {"o": 0}
        save = Mock()
        batch = TurnBatch({}, {}, status={"turns": 0, "skipped": 0}, client_stats=lambda _: {"turns": 0}, save=save)
        with (patch("app.watch.turn_report.jobs.start", return_value=1),
              patch("app.watch.turn_report.jobs.finish") as audit,
              patch("app.watch.turn_report.log_event", side_effect=OSError("fixture audit failure")),
              patch("app.watch.turn_batch.extract.process_turn", side_effect=OSError("fixture retry")),
              self.assertLogs("starwish.watch", level="WARNING")):
            result = batch.run([turn], cursor, force=False, end_safe=30, on_done=None, on_finish=save)
        self.assertEqual(result, 0)
        self.assertEqual((cursor["o"], cursor["f"], cursor["p"]), (0, 1, True))
        save.assert_called_once()
        self.assertEqual(audit.call_args.args[:2], (1, "failed"))

    def test_partial_capture_reports_retry_instead_of_completed_job(self):
        turns = [Turn("claude", user_text="A completed source turn", end=30, turn_complete=True),
                 Turn("claude", user_text="Another source turn waiting for retry", end=60, turn_complete=True)]
        cursor = {"o": 0}
        batch = TurnBatch({}, {}, status={"turns": 0, "skipped": 0}, client_stats=lambda _: {"turns": 0}, save=Mock())
        with patch("app.watch.turn_report.jobs.start", return_value=1), \
             patch("app.watch.turn_report.jobs.finish") as audit, \
             patch("app.watch.turn_report.log_event"), \
             patch("app.watch.turn_batch.extract.process_turn", side_effect=[{}, OSError("fixture retry")]):
            self.assertEqual(batch.run(turns, cursor, force=False, end_safe=60, on_done=None), 1)
        self.assertEqual(audit.call_args.args[:2], (1, "failed"))
        self.assertIn("已归纳 1 轮", audit.call_args.args[2])
        self.assertIn("等待重试", audit.call_args.args[2])
        self.assertEqual(cursor["o"], 30)

    def test_db_checkpoint_failure_restores_nested_session_cursor(self):
        cursor = {"since": 1, "sess": {"one": 2}, "sig": None}
        turns = [Turn("opencode", session_id="one", end=3), Turn("opencode", session_id="two", end=4)]
        save = Mock(side_effect=[None, OSError("fixture session checkpoint")])

        def process(turns, cursor, *, force, on_done, on_finish):
            for turn in turns:
                on_done(turn)
            on_finish()

        with patch.object(opencode_watch, "_signature", return_value=[10, 20]), \
             patch.object(opencode_watch.opencode, "read_new", return_value=(turns, {})):
            with self.assertRaises(OSError):
                opencode_watch.process("fixture.db", cursor, 1, True, process_turns=process, save=save)
        self.assertEqual(cursor, {"since": 1, "sess": {"one": 3}, "sig": None})

    def test_hook_rejects_redirect_without_sending_to_another_host(self):
        with patch.object(notify_transport.http.client, "HTTPConnection") as connect:
            conn = connect.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 307
            response.getheader.return_value = "https://invalid.example/elsewhere"
            self.assertIsNone(notify_transport.post(7860, b"{}", 0.5))
            connect.assert_called_once_with("127.0.0.1", 7860, timeout=0.5)
            conn.request.assert_called_once()
            response.read.assert_not_called()
            conn.close.assert_called_once()

    def test_hook_does_not_spool_an_explicit_rejection(self):
        with patch.object(notify_transport, "ports", return_value=[7860, 7861]), \
             patch.object(notify_transport, "post", return_value="rejected") as post, \
             patch.object(notify_inbox, "append") as append:
            self.assertEqual(notify.send("codex", {"session_id": "fixture"}), "rejected")
        post.assert_called_once()
        append.assert_not_called()

    def test_hook_unrelated_http_success_is_not_a_receipt(self):
        with patch.object(notify_transport.http.client, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"health":"ok"}'
            self.assertIsNone(notify_transport.post(7860, b"{}", 0.5))
            response.read.return_value = b'{"ok":true,"queued":""}'
            self.assertIsNone(notify_transport.post(7860, b"{}", 0.5))
            response.read.return_value = b'{"ok":true,"queued":"payload"}'
            self.assertEqual(notify_transport.post(7860, b"{}", 0.5), "sent")

    def test_path_change_excludes_old_cursors_before_reading(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.watch.watcher.State"):
            root = Path(directory)
            file = root / "logs" / "old.jsonl"
            db = root / "old.db"
            file_cursor, db_cursor = {"c": "claude", "o": 5}, {"c": "opencode", "since": 7}
            cfg = {"watch": {"clients": {
                "claude": {"enabled": True, "path": str(file.parent)},
                "opencode": {"enabled": True, "path": str(db)},
            }}}
            watcher = Watcher()
            watcher.codex_only_session = None
            watcher.state.files = {str(file): file_cursor}
            watcher.state.dbs = {str(db): db_cursor}
            watcher.enqueue("file", str(file))
            watcher.enqueue("db", str(db))
            cfg["watch"]["clients"]["claude"]["path"] = str(root / "logs-new")
            cfg["watch"]["clients"]["opencode"]["path"] = str(root / "other.db")
            with patch("app.watch.watcher.config.load_config", return_value=cfg), \
                 patch("app.watch.transcript_capture.FileSnapshot.try_stat") as stat, \
                 patch("app.watch.watcher.opencode_watch.process") as read:
                self.assertEqual(watcher.drain(), 0)
                stat.assert_not_called()
                read.assert_not_called()
            self.assertEqual(file_cursor, {"c": "claude", "o": 5})
            self.assertEqual(db_cursor, {"c": "opencode", "since": 7})
            scope = SourceScope("opencode", {"path": str(db)}, None)
            self.assertTrue(scope.allows(db))
            self.assertFalse(scope.allows(db / "child"))

    def test_queued_jobs_recheck_monitoring_before_reads_or_cursor_changes(self):
        clients = {"claude": {"enabled": True}, "opencode": {"enabled": True}}
        cfg = {"watch": {"enabled": True, "clients": clients}}
        for disabled in ("client", "all"):
            with self.subTest(disabled=disabled), patch("app.watch.watcher.State"), \
                 patch("app.watch.watcher.config.load_config", return_value=cfg), \
                 patch("app.watch.transcript_capture.FileSnapshot.try_stat") as stat, \
                 patch("app.watch.watcher.opencode_watch.process") as read:
                cfg["watch"]["enabled"] = True
                for entry in clients.values():
                    entry["enabled"] = True
                watcher = Watcher()
                watcher.codex_only_session = None
                file_cursor = {"c": "claude", "o": 21}
                db_cursor = {"c": "opencode", "since": 42}
                watcher.state.files = {"file": file_cursor}
                watcher.state.dbs = {"db": db_cursor}
                watcher.enqueue("file", "file")
                watcher.enqueue("db", "db")
                watcher.q.put(("turn", Turn("claude"), True, ""))
                if disabled == "all":
                    cfg["watch"]["enabled"] = False
                else:
                    for entry in clients.values():
                        entry["enabled"] = False
                with patch.object(watcher, "_llm_ok", return_value=True) as llm, \
                     patch.object(watcher, "_process_turns") as process:
                    self.assertEqual(watcher.drain(), 0)
                for action in (stat, read, llm, process, watcher.state.save):
                    action.assert_not_called()
                self.assertEqual(file_cursor, {"c": "claude", "o": 21})
                self.assertEqual(db_cursor, {"c": "opencode", "since": 42})

    def test_timed_out_worker_prevents_a_second_watcher_generation(self):
        ready = Queue()
        ready.put("first")
        entered, release = threading.Event(), threading.Event()
        prepare, save = Mock(), Mock()
        status = {}

        def handle(item):
            if item == "first":
                entered.set()
                release.wait(timeout=10)

        workers = WatchThreads(poll=Mock(), interval=lambda: 30, ready=ready, handle=handle, status=status)
        workers.start(prepare)
        try:
            self.assertTrue(entered.wait(timeout=5))
            old_worker = next(thread for thread in workers._threads if thread.name.endswith("-work"))
            with patch("app.watch.watch_threads.JOIN_TIMEOUT", 0):
                self.assertFalse(workers.stop(save))
            self.assertFalse(status["running"])
            save.assert_not_called()
            workers.start(prepare)
            prepare.assert_called_once()
            self.assertIn(old_worker, workers._threads)
            release.set()
            old_worker.join(timeout=5)
            self.assertFalse(old_worker.is_alive())
            self.assertTrue(workers.stop(save))
            save.assert_called_once()
            workers.start(prepare)
            self.assertTrue(status["running"])
            self.assertEqual(prepare.call_count, 2)
            self.assertNotIn(old_worker, workers._threads)
        finally:
            release.set()
            workers.stop(save)

    def test_failed_inbox_prepare_does_not_report_running(self):
        status = {"running": False}
        workers = WatchThreads(poll=Mock(), interval=lambda: 30, ready=Queue(), handle=Mock(), status=status)
        try:
            with self.assertRaises(OSError):
                workers.start(Mock(side_effect=OSError("Inbox temporarily unavailable")))
            self.assertFalse(status["running"])
            self.assertEqual(workers._threads, [])
            workers.start(Mock())
            self.assertTrue(status["running"])
        finally:
            workers.stop(Mock())

    def test_mixed_workbuddy_records_share_one_turn_and_keep_safe_offset(self):
        rows = [
            {"type": "message", "role": "user", "session_id": "fixture", "cwd": "workspace", "content": "First question"},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Mixed-format reply"},
                {"type": "tool_use", "name": "read_file", "input": {"path": "notes.md"}},
            ]}},
            {"type": "user", "isSidechain": True, "sessionId": "other", "cwd": "other", "message": {"content": "Side thread"}},
            {"type": "message", "role": "user", "content": "Second question"},
        ]
        encoded = [(json.dumps(row) + "\n").encode() for row in rows]
        base = 304
        turns, safe = adapters.parse("workbuddy", b"".join(encoded) + b'{"truncated":', base, {}, Path("record.jsonl"))
        first, second = turns
        self.assertTrue(first.turn_complete)
        self.assertEqual(first.assistant_text, "Mixed-format reply")
        self.assertEqual(first.tool_summary, "read_file(notes.md)")
        self.assertFalse(second.turn_complete)
        self.assertEqual((second.session_id, second.cwd), ("fixture", "workspace"))
        self.assertEqual(safe, base + sum(map(len, encoded[:-1])))
        self.assertEqual(second.end, base + sum(map(len, encoded)))

    def test_bad_message_shapes_do_not_hide_later_workbuddy_messages(self):
        rows = [
            {"type": "message", "message": "not a message object"},
            {"type": "message", "role": "user", "content": 123},
            {"type": "user", "timestamp": 10**40, "message": {"content": "A valid message"}},
            {"type": "message", "role": "assistant", "content": "A valid reply"},
        ]
        data = b"".join((json.dumps(row) + "\n").encode() for row in rows)
        turns, _ = adapters.parse("codebuddy", data, 0, {}, Path("record.jsonl"))
        turn, = turns
        self.assertEqual((turn.user_text, turn.assistant_text, turn.ts), ("A valid message", "A valid reply", ""))

    def test_inbox_concurrent_append_is_reserved_for_next_replay(self):
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=2) as pool:
            path = Path(directory) / "inbox.jsonl"
            notify_inbox.append(path, "claude", {"session_id": "first"})
            entered = threading.Event()
            finish = threading.Event()
            received = []

            def deliver(client, payload, *, delay):
                received.append(payload["session_id"])
                entered.set()
                finish.wait(10)

            replaying = pool.submit(notify_inbox.replay, path, deliver)
            self.assertTrue(entered.wait(5))
            try:
                pool.submit(notify_inbox.append, path, "claude", {"session_id": "second"}).result(timeout=5)
                self.assertEqual(notify_inbox.replay(path, deliver), 0)
            finally:
                finish.set()
            self.assertEqual(replaying.result(timeout=5), 1)
            self.assertEqual(notify_inbox.replay(path, deliver), 1)
            self.assertEqual(received, ["first", "second"])
            self.assertFalse(path.exists())

    def test_inbox_preserves_only_transient_dispatch_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inbox.jsonl"
            batch = path.with_suffix(".replaying.jsonl")
            path.write_bytes(b'{broken\n[]\n{"client":"claude","payload":17}\n')
            for label in ("before", "retry", "after", "denied"):
                notify_inbox.append(path, "claude", {"session_id": label})
            seen = []

            def deliver(client, payload, *, delay):
                label = payload["session_id"]
                seen.append(label)
                if label == "retry":
                    raise PermissionError("offset file unavailable")
                return {"ok": label != "denied"}

            self.assertEqual(notify_inbox.replay(path, deliver), 2)
            self.assertEqual(seen, ["before", "retry", "after", "denied"])
            self.assertEqual(json.loads(batch.read_bytes())["payload"], {"session_id": "retry"})
            recovered = Mock(return_value={"ok": True})
            self.assertEqual(notify_inbox.replay(path, recovered), 1)
            recovered.assert_called_once_with("claude", {"session_id": "retry"}, delay=0)
            self.assertFalse(batch.exists())
            self.assertFalse(path.exists())

    def test_inbox_pending_batch_is_resumed_before_new_append(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inbox.jsonl"
            notify_inbox.append(path, "codex", {"session_id": "old"})
            path.replace(path.with_suffix(".replaying.jsonl"))
            notify_inbox.append(path, "codex", {"session_id": "new"})
            deliver = Mock()
            self.assertEqual(notify_inbox.replay(path, deliver), 1)
            deliver.assert_called_once_with("codex", {"session_id": "old"}, delay=0)
            self.assertTrue(path.exists())
            deliver.reset_mock()
            self.assertEqual(notify_inbox.replay(path, deliver), 1)
            deliver.assert_called_once_with("codex", {"session_id": "new"}, delay=0)

    def test_unavailable_source_does_not_block_other_sources_or_codex_maintenance(self):
        cfg = {"watch": {"clients": {"claude": {"enabled": True}, "codex": {"enabled": True}}}}
        with (patch("app.watch.watcher.State"),
              patch("app.watch.watcher.config.load_config", return_value=cfg),
              patch("app.watch.watcher.codex_capture.enabled", return_value=True),
              patch("app.watch.watcher.codex_review.spawn") as review):
            watcher = Watcher()
            watcher.codex_only_session = None
            with (patch.object(watcher, "replay_inbox"),
                  patch.object(watcher._transcripts, "scan", side_effect=[PermissionError("fixture"), (0, 0)]),
                  patch.object(watcher._transcripts, "poll") as poll):
                watcher.poll_once(now=0)
            self.assertEqual([call.args[0] for call in poll.call_args_list], ["codex"])
            review.assert_called_once_with(only_session=None)
            self.assertEqual(watcher.q.get_nowait()[:2], ("compact", "codex"))
            self.assertEqual(watcher.public()["clients"]["claude"]["last_error"], "fixture")
            self.assertEqual((watcher.next_review_check, watcher.next_compact_check), (30, 60))

    def test_unavailable_inbox_does_not_block_source_polling(self):
        cfg = {"watch": {"clients": {"claude": {"enabled": True}}}}
        with (patch("app.watch.watcher.State"),
              patch("app.watch.watcher.config.load_config", return_value=cfg),
              patch("app.watch.watcher.codex_capture.enabled", return_value=False)):
            watcher = Watcher()
            watcher.codex_only_session = None
            with (patch.object(watcher, "replay_inbox", side_effect=PermissionError("fixture")),
                  patch.object(watcher._transcripts, "scan", return_value=(0, 0)),
                  patch.object(watcher._transcripts, "poll") as poll):
                watcher.poll_once()
            poll.assert_called_once()
            self.assertIn("fixture", watcher.public()["last_error"])

    def test_scoped_poll_leaves_offline_notices_for_normal_watcher(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.watch.watcher.State"), \
             patch("app.watch.watcher.config.load_config", return_value={"watch": {"enabled": False}}), \
             patch("app.watch.watcher.log_event"):
            path = Path(directory) / "inbox.jsonl"
            notify_inbox.append(path, "claude", {"session_id": "unscoped"})
            watcher = Watcher()
            with patch("app.watch.watcher.inbox_path", return_value=path), patch.object(watcher, "notify") as deliver:
                watcher.codex_only_session = "scoped"
                watcher.poll_once()
                self.assertTrue(path.exists())
                deliver.assert_not_called()
                watcher.codex_only_session = None
                watcher.poll_once()
                self.assertFalse(path.exists())
                deliver.assert_called_once_with("claude", {"session_id": "unscoped"}, delay=0)

    def test_truncated_transcript_resumes_after_partial_record(self):
        cfg = {"watch": {"organize_after": False, "clients": {"claude": {"enabled": True}}}}
        with tempfile.TemporaryDirectory() as directory, patch("app.watch.watcher.State"), \
             patch("app.watch.watcher.config.load_config", return_value=cfg), \
             patch("app.watch.watcher.jobs.start", return_value={}), \
             patch("app.watch.turn_report.jobs.finish"), \
             patch("app.watch.turn_batch.extract.process_turn", return_value={}) as capture:
            watcher = Watcher()
            watcher.codex_only_session = None
            path = Path(directory) / "session.jsonl"
            cfg["watch"]["clients"]["claude"]["path"] = directory
            metadata = b'{"type":"metadata","sessionId":"new"}\n'
            user = b'{"type":"user","message":{"content":"A complete question after the transcript was truncated"}}\n'
            assistant = b'{"type":"assistant","message":{"content":"A complete and useful reply"}}\n'
            path.write_bytes(metadata + user[:30])
            cursor = {"c": "claude", "o": 2048, "s": 2048, "f": 2, "retry": 99, "meta": {"cwd": "obsolete"}}
            watcher.state.files = {str(path): cursor}
            with patch.object(watcher, "_llm_ok", return_value=True):
                self.assertEqual(watcher.process_file(str(path), force=True), 0)
                self.assertEqual(cursor["o"], len(metadata))
                self.assertEqual(cursor["meta"], {"session_id": "new"})
                self.assertEqual(cursor["f"], 0)
                self.assertNotIn("retry", cursor)
                capture.assert_not_called()
                with path.open("ab") as stream:
                    stream.write(user[30:] + assistant)
                self.assertEqual(watcher.process_file(str(path), force=True), 1)
            self.assertEqual(cursor["o"], path.stat().st_size)
            self.assertEqual(capture.call_args.args[0].session_id, "new")

    def test_forced_duplicate_keeps_ordinary_poll_coalesced(self):
        jobs = WatchWorkQueue()
        jobs.enqueue("file", "source", True, "first", 0)
        jobs.enqueue("file", "source", True, "second", 0)
        jobs.started(jobs.ready.get_nowait())
        jobs.enqueue("file", "source", False, "", 0)
        self.assertEqual(jobs.size(), 1)
        second = jobs.ready.get_nowait()
        self.assertEqual(second[-1], "second")
        jobs.started(second)
        jobs.enqueue("file", "source", False, "", 0)
        self.assertEqual(jobs.size(), 1)

    def test_delayed_jobs_are_coalesced_by_kind_and_path(self):
        jobs = WatchWorkQueue()
        jobs.enqueue("file", "source", True, "old", 5)
        jobs.enqueue("file", "source", True, "new", 5)
        jobs.enqueue("codex_review", "source", False, "", 5)
        jobs.release(force_all=True)
        self.assertEqual(jobs.size(), 2)
        self.assertEqual(jobs.ready.get_nowait(), ("file", "source", True, "new"))
        self.assertEqual(jobs.ready.get_nowait(), ("codex_review", "source", False, ""))

    def test_opencode_write_during_read_is_seen_on_next_poll(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opencode.db"
            path.write_bytes(b"fixture")
            key = str(path)
            cursor = {"c": "opencode", "since": 0, "sess": {}}
            state = SimpleNamespace(dbs={key: cursor}, clients={}, save=Mock())
            enqueue = Mock()

            def read_with_new_write(*args):
                path.with_name(path.name + "-wal").write_bytes(b"new write")
                return [], {"pending_min": None, "max_seen": 10}

            def finalize_empty_batch(*args, on_finish, **kwargs):
                on_finish()
                return 0

            with patch.object(opencode_watch.opencode, "read_new", side_effect=read_with_new_write):
                self.assertEqual(opencode_watch.process(key, cursor, 45, False,
                                                       process_turns=finalize_empty_batch, save=state.save), 0)
            self.assertEqual(cursor["since"], 10)
            self.assertEqual(len(cursor["sig"]), 2)
            opencode_watch.poll(state, "opencode", {"path": key}, {}, 20.0, enqueue)
            enqueue.assert_called_once_with("db", key)

    def test_transcript_path_lookup_does_not_accept_outside_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "logs"
            root.mkdir()
            denied = Path(directory) / "session-id.jsonl"
            denied.touch()
            notice = TranscriptNotice.from_payload({"session_id": "session-id"})
            ccfg = {"path": str(root)}
            with patch.object(adapters, "discover", return_value=[(denied, 20, 1)]):
                self.assertIsNone(notice.find_file("codex", ccfg, 3, SourceScope("codex", ccfg, None)))

    def test_notice_lookup_prefers_the_newest_admitted_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "logs"
            root.mkdir()
            denied = Path(directory) / "outside-session-id.jsonl"
            allowed = root / "inside-session-id.jsonl"
            ccfg = {"path": str(root)}
            notice = TranscriptNotice.from_payload({"session_id": "session-id"})
            with patch.object(adapters, "discover", return_value=[(allowed, 10, 1), (denied, 20, 1)]):
                self.assertEqual(notice.find_file("codex", ccfg, 3, SourceScope("codex", ccfg, None)), allowed)

    def test_transcript_path_lookup_respects_selected_session_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "session-id.jsonl"
            path.touch()
            notice = TranscriptNotice.from_payload({"session_id": "session-id", "transcript_path": str(path)})
            ccfg = {"path": str(root)}
            with patch.object(adapters, "discover", return_value=[(path, 20, 1)]):
                self.assertIsNone(notice.find_file("codex", ccfg, 3, SourceScope("codex", ccfg, "session-id")))

    def test_db_notification_reports_only_actually_queued_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "allowed.db"
            outside = Path(directory) / "outside.db"
            state = SimpleNamespace(dbs={str(outside): {"c": "opencode"}})
            policy = WatchPolicy({"clients": {"opencode": {"enabled": True, "path": str(path)}}}, None)
            enqueue = Mock()
            notice = WatchNotification(state, enqueue, Mock(), Mock())

            self.assertFalse(notice.dispatch("opencode", {}, 1.5, policy)["ok"])
            enqueue.assert_not_called()
            state.dbs[str(path)] = {"c": "opencode"}
            self.assertEqual(notice.dispatch("opencode", {}, 1.5, policy), {"ok": True, "queued": "db"})
            enqueue.assert_called_once_with("db", str(path), force=True, delay=1.5)
