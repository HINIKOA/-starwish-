import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app.watch import extract
from app.watch.adapters import CodexReviewReader, parse_codex
from app.watch.codex_review_queue import CodexReviewQueue
from app.watch.turns import Turn
from app.watch.watcher import Watcher


SOURCE = "11111111-1111-4111-8111-111111111111"
TARGET = "22222222-2222-4222-8222-222222222222"
ENV = {"STARWISH_CODEX_DELEGATION_SOURCE": SOURCE, "STARWISH_CODEX_DELEGATION_TARGET": TARGET}
SCOPE = {"STARWISH_WATCH_CODEX_ONLY_SESSION": TARGET}


def event(kind, *, turn_id="turn-1", thread_id=TARGET, **fields):
    return json.dumps({"type": "event_msg", "payload": {
        "type": kind, "thread_id": thread_id, "turn_id": turn_id, **fields
    }}).encode() + b"\n"


def item(kind, content, **fields):
    return event("item_completed", item={"type": kind, "content": [{"type": "text", "text": content}], **fields})


def relay(source=SOURCE, namespace="codex_app", name="send_message_to_thread", turn_id="turn-1"):
    return event("item_completed", turn_id=turn_id, item={
        "type": "FunctionCallOutput", "namespace": namespace, "name": name,
        "output": f"<codex_delegation>\n  <source_thread_id>{source}</source_thread_id>\n"
                  "  <input>Fictional test preference\nsecond line</input>\n</codex_delegation>",
    })


def parse(data):
    return parse_codex("codex", data, 0, {"session_id": TARGET}, Path("fixture.jsonl"))


class CodexCaptureTest(unittest.TestCase):
    def test_review_reader_bounds_partial_line_and_keeps_absolute_resume_offset(self):
        path = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")
        tid = "33333333-3333-4333-8333-333333333333"
        initial = 40
        context = {"type": "turn_context", "payload": {"turn_id": tid, "cwd": str(Path.cwd())}}
        normal = (event("task_started", turn_id=tid) + json.dumps(context).encode() + b"\n"
                  + event("user_message", turn_id=tid, message="Valid after overflow")
                  + event("task_complete", turn_id=tid, last_agent_message="Answer"))
        fake = event("user_message", turn_id=tid, message="Not a separate line")

        with patch("app.watch.codex_review_reader.MAX_REVIEW_LINE_BYTES", 512):
            reader = CodexReviewReader(path, initial)
            self.assertEqual(reader.feed(b"x" * 400), ([], initial))
            self.assertEqual(reader.feed(b"x" * 250), ([], initial))
            self.assertLessEqual(len(reader.tail), 512)
            turns, safe = reader.feed(fake + normal)
        self.assertEqual(safe, initial + 650 + len(fake + normal))
        turn, = turns
        self.assertEqual((turn.start, turn.user_text, turn.native_turn_id),
                         (initial + 650 + len(fake), "Valid after overflow", tid))

    def test_review_checkpoint_failure_rebuilds_reader_before_resuming(self):
        queue = CodexReviewQueue()
        review = {"o": 0}
        enqueue = Mock()
        save = Mock(side_effect=[OSError("fixture checkpoint"), None])
        cfg = {"evolve": {"nudge_interval": 1}}
        tid = "33333333-3333-4333-8333-333333333333"
        context = {"type": "turn_context", "payload": {"turn_id": tid, "cwd": str(Path.cwd())}}
        data = (event("task_started", turn_id=tid)
                + json.dumps(context).encode() + b"\n"
                + event("user_message", turn_id=tid, message="A complete review fixture")
                + event("task_complete", turn_id=tid, last_agent_message="Result"))
        with (TemporaryDirectory() as tmp,
              patch("app.watch.codex_review_queue.CHUNK_BYTES", len(data)),
              patch("app.watch.codex_review_queue.codex_review.ingest", side_effect=[1, 0]) as ingest,
              patch("app.watch.codex_review_queue.codex_review.spawn") as spawn):
            path = Path(tmp) / f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl"
            path.write_bytes(data + event("task_started", turn_id=SOURCE))
            key = str(path)
            queue_args = {"enqueue": enqueue, "save": save, "only_session": TARGET}
            with self.assertRaises(OSError):
                queue.process(key, review, cfg, **queue_args)
            self.assertEqual(review["o"], 0)
            self.assertGreater(review["retry"], 0)
            self.assertFalse(queue.readers or queue.targets)
            enqueue.assert_not_called()
            spawn.assert_not_called()

            queue.process(key, review, cfg, **queue_args)
            self.assertEqual(review["o"], len(data))
            self.assertNotIn("retry", review)
            self.assertEqual(queue.readers[key].offset, len(data))
            self.assertEqual([call.args[0].native_turn_id for call in ingest.call_args_list], [tid, tid])
            enqueue.assert_called_once_with("codex_review", key)

    def test_more_than_32_multichunk_sessions_finish_with_bounded_readers(self):
        cfg = {"watch": {"enabled": True, "clients": {"codex": {"enabled": True}}}}
        turn_id = "33333333-3333-4333-8333-333333333333"
        with (TemporaryDirectory() as tmp, patch("app.watch.watcher.State"),
              patch("app.watch.watcher.config.load_config", return_value=cfg),
              patch("app.watch.codex_review_queue.READER_LIMIT", 32),
              patch("app.watch.codex_review_queue.CHUNK_BYTES", 128),
              patch("app.watch.codex_review_queue.codex_review.ingest", return_value=1) as ingest):
            cfg["watch"]["clients"]["codex"]["path"] = tmp
            watcher = Watcher()
            watcher.codex_only_session = None
            watcher.state.files = {}
            sessions = [f"00000000-0000-4000-8000-{i:012x}" for i in range(35)]
            context = json.dumps({"type": "turn_context", "payload": {"cwd": tmp, "turn_id": turn_id}}).encode() + b"\n"
            for sid in sessions:
                path = Path(tmp) / f"rollout-2026-01-01T10-00-00-{sid}.jsonl"
                data = (event("task_started", turn_id=turn_id, thread_id=sid) + context
                        + event("user_message", turn_id=turn_id, thread_id=sid, message="x" * 500)
                        + event("task_complete", turn_id=turn_id, thread_id=sid, last_agent_message="Answer"))
                path.write_bytes(data)
                watcher.state.files[str(path)] = {"c": "codex", "review": {"o": 0}}
                watcher.enqueue("codex_review", str(path))

            for _ in range(len(sessions) * (len(data) // 128 + 5)):
                if watcher.q.empty():
                    break
                watcher.handle(watcher.q.get_nowait())
                self.assertLessEqual(len(watcher._review_queue.readers), 32)
            self.assertTrue(watcher.q.empty(), "resume jobs cycled without reaching EOF")
            self.assertCountEqual([call.args[0].session_id for call in ingest.call_args_list], sessions)
            self.assertTrue(all(f["review"]["o"] == len(data) for f in watcher.state.files.values()))
            self.assertFalse(watcher._review_queue.waiting or watcher._review_queue.targets)

    def test_duplicate_native_start_preserves_checkpoint_and_matching_context(self):
        tid = "33333333-3333-4333-8333-333333333333"
        path = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")

        def context(turn_id, cwd):
            return json.dumps({"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": cwd}}).encode() + b"\n"

        with TemporaryDirectory() as directory:
            first = event("task_started", turn_id=tid)
            prefix = first + context(tid, directory) + first + context(SOURCE, directory + "-other")
            reader = CodexReviewReader(path, 0)
            self.assertEqual(reader.feed(prefix), ([], 0))
            self.assertEqual(reader.decoder.meta["cwd"], directory)
            turns, safe = reader.feed(event("user_message", turn_id=tid, message="Prompt")
                                      + event("task_complete", turn_id=tid, last_agent_message="Answer"))
            turn, = turns
            self.assertEqual((turn.start, turn.native_turn_id, turn.cwd), (0, tid, directory))
            self.assertEqual(safe, reader.offset)

    def test_modern_and_legacy_mirrors_count_once(self):
        data = (event("task_started") + event("user_message", message="Prompt") + item("UserMessage", "Prompt")
                + item("AgentMessage", "Progress", phase="commentary")
                + item("AgentMessage", "Answer", phase="final_answer")
                + event("agent_message", message="Answer") + event("task_complete"))
        turns, offset = parse(data)
        self.assertEqual(offset, len(data))
        self.assertEqual([(t.user_text, t.assistant_text, t.delegated) for t in turns], [("Prompt", "Answer", False)])

    def test_native_and_legacy_each_work_alone(self):
        for user, assistant in [
            (item("UserMessage", "Prompt"), item("AgentMessage", "Answer", phase="final_answer")),
            (event("user_message", message="Prompt"), event("agent_message", message="Answer")),
        ]:
            turns, _ = parse(user + assistant + event("task_complete"))
            self.assertEqual([(t.user_text, t.assistant_text, t.turn_complete) for t in turns],
                             [("Prompt", "Answer", True)])

    def test_legacy_cross_thread_events_cannot_complete_a_native_turn(self):
        tid = "33333333-3333-4333-8333-333333333333"
        path = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")
        with TemporaryDirectory() as directory:
            context = {"type": "turn_context", "payload": {"cwd": directory, "turn_id": tid}}
            conflict = {"type": "event_msg", "payload": {"type": "task_complete", "thread_id": SOURCE,
                                                          "turn_id": tid, "last_agent_message": "Wrong thread"}}
            corrupt = {"type": "session_meta", "payload": {"id": [TARGET], "cwd": {"bad": True}}}
            data = (event("task_started", turn_id=tid) + json.dumps(context).encode() + b"\n"
                    + json.dumps(corrupt).encode() + b"\n" + event("user_message", turn_id=tid, message="Prompt")
                    + json.dumps(conflict).encode() + b"\n"
                    + event("task_complete", turn_id=tid, last_agent_message="Correct thread"))
            reader = CodexReviewReader(path, 0)
            turns, safe = reader.feed(data)
            self.assertEqual(safe, len(data))
            turn, = turns
            self.assertEqual((turn.session_id, turn.native_turn_id, turn.assistant_text, turn.cwd),
                             (TARGET, tid, "Correct thread", directory))

    def test_foreign_thread_context_cannot_set_native_workspace(self):
        tid = "33333333-3333-4333-8333-333333333333"
        path = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")

        def context(thread, cwd):
            payload = {"turn_id": tid, "thread_id": thread, "cwd": cwd}
            return json.dumps({"type": "turn_context", "payload": payload}).encode() + b"\n"

        with TemporaryDirectory() as directory:
            for local in (b"", context(TARGET, directory)):
                with self.subTest(has_local_context=bool(local)):
                    data = (event("task_started", thread_id=TARGET, turn_id=tid) + local
                            + event("user_message", thread_id=TARGET, turn_id=tid, message="Prompt")
                            + context(SOURCE, directory + "-other")
                            + event("task_complete", thread_id=TARGET, turn_id=tid, last_agent_message="Answer"))
                    reader = CodexReviewReader(path, 0)
                    turns, safe = reader.feed(data)
                    turn, = turns
                    self.assertEqual(safe, len(data))
                    self.assertEqual(turn.cwd, directory if local else "")
                    self.assertEqual(turn.native_turn_id, tid if local else "")

    def test_ordinary_native_turn_survives_poll_before_user_message(self):
        turn_id = "33333333-3333-4333-8333-333333333333"
        path = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")
        cwd = str(Path.cwd())
        meta = json.dumps({"type": "session_meta", "payload": {"id": TARGET}}).encode() + b"\n"
        start = event("task_started", turn_id=turn_id)
        context = json.dumps({"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": cwd}}).encode() + b"\n"
        end = (event("user_message", turn_id=turn_id, message="Prompt")
               + event("task_complete", turn_id=turn_id, last_agent_message="Answer"))
        data = meta + start + context + end

        with patch.dict(os.environ, {}, clear=True):
            for first_poll in (meta + start, meta + start + context):
                with self.subTest(bytes_read=len(first_poll)):
                    turns, offset = parse_codex("codex", first_poll, 0, {}, path)
                    self.assertEqual((turns, offset), ([], len(meta)))
                    turns, offset = parse_codex("codex", data[offset:], offset, {}, path)
                    self.assertEqual(offset, len(data))
                    self.assertEqual([(t.native_turn_id, t.cwd, t.turn_complete) for t in turns],
                                     [(turn_id, cwd, True)])

    def test_only_opted_in_matching_active_relay_is_captured(self):
        start, end = event("task_started"), event("task_complete")
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(parse(start + relay() + end)[0])
        with patch.dict(os.environ, ENV):
            for rejected in [relay(source=TARGET), relay(namespace="other"), relay(name="other"), relay(turn_id="other")]:
                self.assertFalse(parse(start + rejected + end)[0])
            self.assertFalse(parse(relay() + end)[0])
            with patch.dict(os.environ, {"STARWISH_CODEX_DELEGATION_TARGET": "33333333-3333-4333-8333-333333333333"}):
                self.assertFalse(parse(start + relay() + end)[0])
            self.assertEqual(parse(start), ([], 0))
            self.assertEqual(parse(start + relay())[1], 0)
            self.assertFalse(parse(start + relay() + event("turn_aborted"))[0])
            data = start + relay() * 2 + item("AgentMessage", "Answer", phase="final_answer") + end
            turns, offset = parse(data)
            self.assertEqual(offset, len(data))
            self.assertEqual([(t.user_text, t.assistant_text, t.delegated, t.turn_complete) for t in turns],
                             [("Fictional test preference\nsecond line", "Answer", True, True)])

    def test_review_reader_carries_partial_records_and_restarts_from_safe_offset(self):
        turn_id = "33333333-3333-4333-8333-333333333333"
        path = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")
        cwd = str(Path.cwd())
        start = event("task_started", turn_id=turn_id)
        context = json.dumps({"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": cwd}}).encode() + b"\n"
        end = (event("user_message", turn_id=turn_id, message="Prompt")
               + event("task_complete", turn_id=turn_id, last_agent_message="Answer"))
        prefix = start + context + end[:9]
        with patch.dict(os.environ, {}, clear=True):
            reader = CodexReviewReader(path, 0)
            self.assertEqual(reader.feed(prefix), ([], 0))
            self.assertEqual(reader.offset, len(prefix))
            results = [reader.feed(end[9:]), CodexReviewReader(path, 0).feed(start + context + end)]
        for turns, safe in results:
            self.assertEqual(safe, len(start + context + end))
            self.assertEqual([(t.native_turn_id, t.user_text, t.assistant_text, t.cwd) for t in turns],
                             [(turn_id, "Prompt", "Answer", cwd)])

    def test_idle_does_not_store_pending_delegation(self):
        with patch.dict(os.environ, ENV), patch.object(extract, "process_turn") as process, \
             patch("app.watch.watcher.State"), patch("app.watch.watcher.config.load_config", return_value={"watch": {}}):
            turns, safe = parse(event("task_started") + relay())
            Watcher()._process_turns(turns, None, force=True, end_safe=safe)
        process.assert_not_called()

    def test_single_session_scope_filters_sources_and_payload_fallback(self):
        cfg = {"watch": {"clients": {"codex": {"enabled": True}, "claude": {"enabled": True}}}}
        with patch.dict(os.environ, SCOPE), patch("app.watch.watcher.State"), \
             patch("app.watch.watcher.config.load_config", return_value=cfg), \
             patch("app.watch.adapters.find_session_file", return_value=None) as find:
            watcher = Watcher()
            allowed = Path(f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl")
            other = allowed.with_name(allowed.name.replace(TARGET, SOURCE))
            self.assertEqual(watcher.enabled_clients(), ["codex"])
            cfg["watch"]["clients"]["codex"]["path"] = "."
            scope = watcher._policy(cfg).source("codex")
            self.assertTrue(scope.allows(allowed))
            self.assertFalse(scope.allows(other))
            self.assertFalse(watcher.notify("codex", {"session_id": SOURCE})["ok"])
            find.assert_not_called()
            self.assertFalse(watcher.notify("codex", {
                "session_id": TARGET, "prompt": "Fixture", "last_assistant_message": "Fixture answer"
            })["ok"])
            self.assertTrue(watcher.q.empty())

    def test_scope_rejects_rollout_with_conflicting_session_metadata(self):
        cfg = {"watch": {"clients": {"codex": {"enabled": True}}}}
        with patch.dict(os.environ, SCOPE), patch("app.watch.watcher.State"), \
             patch("app.watch.watcher.config.load_config", return_value=cfg), TemporaryDirectory() as tmp:
            cfg["watch"]["clients"]["codex"]["path"] = tmp
            watcher = Watcher()
            path = Path(tmp) / f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl"
            path.write_bytes(json.dumps({"type": "session_meta", "payload": {"id": SOURCE}}).encode() + b"\n"
                             + item("UserMessage", "Fixture") + event("task_complete"))
            meta = {"session_id": TARGET, "cwd": tmp}
            cursor = {"c": "codex", "o": 0, "meta": dict(meta)}
            watcher.state.files = {str(path): cursor}
            with patch.object(watcher, "_llm_ok", return_value=True), patch.object(watcher, "_process_turns") as process:
                self.assertEqual(watcher.process_file(str(path)), 0)
            process.assert_not_called()
            self.assertEqual(cursor["meta"], meta)
            self.assertEqual(cursor["o"], 0)

    def test_scoped_review_rejects_completed_batch_with_conflicting_metadata(self):
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, SCOPE),
              patch("app.watch.watcher.State"),
              patch("app.watch.codex_review_queue.codex_review.ingest") as ingest):
            cfg = {"watch": {"clients": {"codex": {"enabled": True, "path": tmp}}}}
            watcher = Watcher()
            path = Path(tmp) / f"rollout-2026-01-01T10-00-00-{TARGET}.jsonl"
            tid = "33333333-3333-4333-8333-333333333333"
            context = {"type": "turn_context", "payload": {"cwd": tmp, "turn_id": tid}}
            conflict = {"type": "session_meta", "payload": {"id": SOURCE}}
            completed = (event("task_started", turn_id=tid) + json.dumps(context).encode() + b"\n"
                         + event("user_message", turn_id=tid, message="A review fixture")
                         + event("task_complete", turn_id=tid, last_agent_message="Result"))
            turns, _ = CodexReviewReader(path, 0).feed(completed)
            self.assertEqual(turns[0].native_turn_id, tid)
            path.write_bytes(completed + json.dumps(conflict).encode() + b"\n")
            review = {"o": len(completed) + 1000}
            watcher.state.files = {str(path): {"c": "codex", "review": review}}
            with patch("app.watch.watcher.config.load_config", return_value=cfg):
                watcher._process_codex_review(str(path))
            ingest.assert_not_called()
            self.assertEqual(review["o"], len(completed) + 1000)
            self.assertNotIn("file_id", review)
            self.assertEqual(review["s"], path.stat().st_size)

    def test_review_ingest_failure_and_audit_failure_commit_only_retry_marker(self):
        queue = CodexReviewQueue()
        review = {"o": 5, "file_id": [1, 1], "s": 9}
        save = Mock()
        with (patch.object(queue, "_ingest", side_effect=OSError("fixture insert failure")),
              patch("app.watch.codex_review_queue.log_event", side_effect=OSError("fixture log failure")),
              TemporaryDirectory() as directory,
              self.assertLogs("starwish.watch", level="WARNING")):
            path = Path(directory) / "empty.jsonl"
            path.write_bytes(b"")
            queue.process(str(path), review, {}, enqueue=Mock(), save=save, only_session=None)
        self.assertGreater(review.pop("retry"), 0)
        self.assertEqual(review, {"o": 5, "file_id": [1, 1], "s": 9})
        self.assertFalse(queue.readers)
        save.assert_called_once()

    def test_delegated_memory_does_not_update_profile_or_learn_skills(self):
        t = Turn("codex", TARGET, user_text="Sample", delegated=True)
        output = json.dumps({"items": [
            {"kind": "preference", "text": "Fictional taste", "importance": 5},
            {"kind": "task", "text": "Do not change a real task"},
        ]})
        with patch.object(extract.store, "open_tasks", return_value=[]) as open_tasks, \
             patch.object(extract, "llm", return_value=output) as llm, \
             patch.object(extract, "log_event"), \
             patch.object(extract.stars, "add_star", return_value={}) as star, \
             patch.object(extract.core, "create_proposal") as core, \
             patch.object(extract.store, "upsert_fragment") as task, \
             patch("app.evolve.review.on_turn") as learn:
            result = extract.process_turn(t, {"watch": {}})
        self.assertEqual(result["stars"], 1)
        self.assertEqual(star.call_args.kwargs["source"], "watch:codex:delegated")
        prompt = llm.call_args.args[0][0]["content"]
        self.assertIn("【虚构测试输入】Sample", prompt)
        self.assertNotIn("【主人】", prompt)
        self.assertIn("科学记忆的 category", prompt)
        open_tasks.assert_not_called()
        core.assert_not_called()
        task.assert_not_called()
        learn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
