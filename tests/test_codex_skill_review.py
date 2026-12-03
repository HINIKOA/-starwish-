import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

from app import config, db
from app.evolve import codex_review, codex_review_candidates, codex_review_intake, codex_skill_document, review, skills
from app.watch.turns import Turn

_ONE = "11111111-2222-3333-4444-0123456789ab"
_TWO = "22222222-2222-3333-4444-0123456789ab"
_NAME = "codex-verify-digest"
_SKILL = f"---\nname: {_NAME}\ndescription: Compare stable artifact digests\n---\n# Procedure\nCompare the digest before publishing."


class CodexSkillReviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="starwish-review-scope-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "repo"
        self.other = root / "other"
        for workspace in (self.repo, self.other):
            (workspace / ".git").mkdir(parents=True)
        self.soul = root / "soul"
        self.soul.mkdir()
        paths = patch.multiple(config, SOUL_DIR=self.soul, CONFIG_PATH=self.soul / "config.json",
                               DB_PATH=self.soul / "soul.db", EVENTS_PATH=self.soul / "events.jsonl",
                               ARCHIVE_DIR=self.soul / "archive", SNAPSHOT_DIR=self.soul / "snapshot",
                               STATE_PATH=self.soul / "state.json")
        self.addCleanup(paths.stop)
        paths.start()
        config.CONFIG_PATH.write_text(json.dumps({"evolve": {"nudge_interval": 2, "approval": "auto"}}), encoding="utf-8")
        ready = patch("app.maintenance.llm_ready", return_value=True)
        ready.start()
        self.addCleanup(ready.stop)
        self.grant(self.repo)
        self.grant(self.other)
        self.cfg = config.load_config()

    def grant(self, workspace, mode=1):
        path = self.soul / "graphflow-workspaces.sqlite3"
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(workspace)))).hexdigest()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY,path TEXT,approved INTEGER)")
            conn.execute("INSERT OR REPLACE INTO workspaces VALUES (?,?,?)", (key, str(workspace), mode))

    def turn(self, n, session=_ONE, root=None, note="", delegated=False, complete=True):
        return Turn("codex", session_id=session, cwd=str(root or self.repo), user_text=f"user-{n}-{note}",
                    assistant_text="Compare results before publication.", turn_complete=complete, delegated=delegated,
                    native_turn_id=f"{n:08x}-2222-3333-4444-0123456789ab")

    def add(self, *args, **kwargs):
        return codex_review.ingest(self.turn(*args, **kwargs), self.cfg)

    def queue_state(self):
        with db.get_conn() as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT session_id,reviewed,user_text FROM codex_review_turns ORDER BY seq")]

    @staticmethod
    def output(action="create", **kwargs):
        op = {"action": action, "name": _NAME, "content": _SKILL, **kwargs}
        return json.dumps({"skills": [op]})

    def test_atomic_count_and_one_batch_with_duplicate_turn(self):
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sorted(pool.map(self.add, [1, 1, 2, 2])), [0, 0, 1, 2])
        entered, release = threading.Event(), threading.Event()

        def model(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.output()

        with patch("app.maintenance.chat", side_effect=model) as complete, ThreadPoolExecutor(2) as pool:
            first = pool.submit(codex_review.run_once, self.cfg)
            try:
                self.assertTrue(entered.wait(5))
                self.assertIsNone(pool.submit(codex_review.run_once, self.cfg).result(timeout=5))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5), {"ok": True, "turns": 2, "samples": 2, "staged": 1})
        complete.assert_called_once()
        self.assertEqual(self.queue_state(), [(_ONE, 1, None), (_ONE, 1, None)])
        self.assertEqual(self.add(1), 0)
        item, = skills.list_pending()
        self.assertEqual((item["source"], item["session_id"]), ("review:codex", _ONE))
        self.assertIsNone(skills.find(_NAME), "Generic auto-approval must not apply scoped proposals.")

    def test_malformed_turn_is_rejected_before_reading_workspace(self):
        cases = {"session_id": 17, "native_turn_id": ["invalid"], "user_text": None, "assistant_text": {}}
        with patch.object(codex_review_intake, "git_root") as find_root:
            for field, invalid in cases.items():
                with self.subTest(field=field):
                    turn = self.turn(1)
                    setattr(turn, field, invalid)
                    self.assertEqual(codex_review.ingest(turn, self.cfg), 0)
        find_root.assert_not_called()

    def test_revocation_at_intake_transaction_prevents_inserting_turn(self):
        with patch.object(codex_review_intake, "authorized", side_effect=[True, False]) as authorize:
            self.assertEqual(self.add(1), 0)
        self.assertEqual(authorize.call_count, 2)
        self.assertEqual(self.queue_state(), [])

    def test_publish_recheck_does_not_parse_unrelated_review_limits(self):
        with patch.object(codex_review.store, "live", return_value=True), \
             patch.object(codex_review, "_authorized", return_value=True), \
             patch.object(config, "load_config", return_value={"evolve": {"nudge_interval": "invalid"}}):
            self.assertTrue(codex_review._can_publish((str(self.repo), _ONE), "fixture"))

    def test_scope_excludes_other_sessions_workspace_and_legacy_buffer(self):
        self.add(11, session=_TWO, note="OTHER_SESSION")
        self.add(12, root=self.other, note="OTHER_WORKSPACE")
        self.add(1, note="TARGET_A")
        self.add(2, note="TARGET_B")
        review._save_buf([{"t": 1, "session": _TWO, "user": "LEGACY_PRIVATE", "reply": "", "skills": []}])
        with patch("app.maintenance.chat", return_value=self.output()) as model:
            result = codex_review.run_once(self.cfg)
        self.assertEqual(result["staged"], 1)
        messages = json.dumps(model.call_args.args[0])
        for marker in ("TARGET_A", "TARGET_B"):
            self.assertIn(marker, messages)
        for marker in ("OTHER_SESSION", "OTHER_WORKSPACE", "LEGACY_PRIVATE"):
            self.assertNotIn(marker, messages)
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_model_accepts_null_reply_and_preserves_turn_order(self):
        self.add(1)
        self.add(2)
        with db.get_conn() as conn:
            conn.execute("UPDATE codex_review_turns SET reply_text=NULL WHERE user_text='user-1-'")
        with patch("app.maintenance.chat", return_value=self.output()) as model:
            result = codex_review.run_once(self.cfg)
        turns = json.loads(model.call_args.args[0][1]["content"])["turns"]
        self.assertEqual(result["samples"], 2)
        self.assertEqual([turn["user"] for turn in turns], ["user-1-", "user-2-"])
        self.assertEqual(turns[0]["assistant"], "")

    def test_model_is_not_called_if_lease_expires_while_preparing_catalog(self):
        self.add(1)
        self.add(2)

        def catalog(marker):
            with db.get_conn() as conn:
                conn.execute("UPDATE codex_review_jobs SET until=0")
            return []

        with (patch("app.evolve.codex_review_model.candidates.catalog", side_effect=catalog),
              patch("app.maintenance.chat") as chat):
            self.assertIsNone(codex_review.run_once(self.cfg))
        chat.assert_not_called()
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_empty_review_cannot_retire_turns_if_lease_expires_at_commit(self):
        self.add(1)
        self.add(2)
        finish = codex_review.store.finish

        def expire_and_finish(*args, **kwargs):
            with db.get_conn() as conn:
                conn.execute("UPDATE codex_review_jobs SET until=0")
            return finish(*args, **kwargs)

        with (patch("app.maintenance.chat", return_value='{"skills":[]}'),
              patch.object(codex_review.store, "finish", side_effect=expire_and_finish) as commit):
            self.assertIsNone(codex_review.run_once(self.cfg))
        commit.assert_called_once()
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_model_failure_cannot_defer_an_expired_lease(self):
        self.add(1)
        self.add(2)

        def fail(*args, **kwargs):
            with db.get_conn() as conn:
                conn.execute("UPDATE codex_review_jobs SET until=0")
            raise ValueError("failed after lease expiry")

        with patch("app.maintenance.chat", side_effect=fail):
            self.assertIsNone(codex_review.run_once(self.cfg))
        with db.get_conn() as conn:
            job = conn.execute("SELECT phase,until FROM codex_review_jobs").fetchone()
        self.assertEqual(tuple(job), ("model", 0))
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_model_error_after_revocation_does_not_schedule_retry(self):
        self.add(1)
        self.add(2)

        def revoke_and_fail(*args, **kwargs):
            self.grant(self.repo, 0)
            raise ValueError("failed after revocation")

        with patch("app.maintenance.chat", side_effect=revoke_and_fail):
            self.assertIsNone(codex_review.run_once(self.cfg))
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM codex_review_jobs").fetchone()[0], 0)
        self.assertEqual(self.queue_state(), [(_ONE, 1, None), (_ONE, 1, None)])

    def test_provider_timeout_retries_without_retiring_turns(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", side_effect=httpx.ReadTimeout("fixture")):
            self.assertEqual(codex_review.run_once(self.cfg), {"ok": False, "retry": True})
        self.assertEqual(review.status()["codex_review"]["retry"], 1)
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_unexpected_error_surfaces_without_scheduling_a_model_retry(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", side_effect=RuntimeError("fixture")):
            with self.assertRaisesRegex(RuntimeError, "fixture"):
                codex_review.run_once(self.cfg)
        with db.get_conn() as conn:
            job = conn.execute("SELECT phase FROM codex_review_jobs").fetchone()
        self.assertEqual(job[0], "model")
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_malformed_review_shape_is_retryable_not_an_empty_review(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", return_value='{"skills":{}}'):
            self.assertEqual(codex_review.run_once(self.cfg), {"ok": False, "retry": True})
        self.assertFalse(skills.list_pending())
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)

    def test_failed_model_can_retry_and_revoked_scope_does_not_publish(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", side_effect=ValueError("invalid json")):
            self.assertEqual(codex_review.run_once(self.cfg), {"ok": False, "retry": True})
        self.assertEqual(sum(not row[1] for row in self.queue_state()), 2)
        self.assertEqual(review.status()["codex_review"]["retry"], 1)
        self.assertIsNone(codex_review.run_once(self.cfg))

        def revoke(*args, **kwargs):
            self.grant(self.repo, 0)
            return self.output()

        with (patch("app.evolve.codex_review_store.time.time", return_value=time.time() + 61),
              patch("app.maintenance.chat", side_effect=revoke)):
            self.assertIsNone(codex_review.run_once(self.cfg))
        self.assertFalse(skills.list_pending())
        self.assertEqual(self.queue_state(), [(_ONE, 1, None), (_ONE, 1, None)])

    def test_revoking_after_staging_prevents_approval_without_losing_the_item(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", return_value=self.output()):
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 1)
        item, = skills.list_pending()
        self.grant(self.repo, 0)
        self.assertFalse(skills.decide_pending(item["id"], True)["success"])
        self.assertEqual(skills.list_pending()[0]["status"], "failed")
        self.assertIsNone(skills.find(_NAME))
        self.grant(self.repo)
        self.assertTrue(skills.decide_pending(item["id"], True)["success"])

    def test_model_retry_reaches_approval_and_patch_is_limited_to_scoped_skill(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", return_value="not-json"):
            self.assertEqual(codex_review.run_once(self.cfg), {"ok": False, "retry": True})
        with (patch("app.evolve.codex_review_store.time.time", return_value=time.time() + 61),
              patch("app.maintenance.chat", return_value=self.output())):
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 1)
        item, = skills.list_pending()
        self.assertTrue(skills.decide_pending(item["id"], True)["success"])
        self.add(3)
        self.add(4)
        self.add(5, root=self.other)
        self.add(6, root=self.other)
        patch_op = self.output("patch", old_string="before publishing.", new_string="before publishing twice.")
        with patch("app.maintenance.chat", return_value=patch_op) as model:
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 1)
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 0)
        this_repo, other_repo = (json.loads(call.args[0][-1]["content"]) for call in model.call_args_list)
        self.assertIn(_NAME, this_repo["existing_skills"])
        self.assertNotIn(_NAME, other_repo["existing_skills"])
        self.assertNotIn("twice", skills.view(_NAME, bump_view=False)["content"])

    def test_only_manually_granted_completed_ordinary_turns_are_counted(self):
        self.grant(self.other, 2)
        self.assertEqual(self.add(1, root=self.other), 0)
        self.assertEqual(self.add(2, delegated=True), 0)
        self.assertEqual(self.add(3, complete=False), 0)
        self.assertEqual(self.add(4, session="legacy"), 0)
        self.assertEqual(self.add(5), 1)
        self.assertEqual(len(self.queue_state()), 1)

    def test_approval_revalidates_the_exact_patch_and_current_skill_name(self):
        self.add(1)
        self.add(2)
        with patch("app.maintenance.chat", return_value=self.output()):
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 1)
        created, = skills.list_pending()
        self.assertTrue(skills.decide_pending(created["id"], True)["success"])
        self.add(3)
        self.add(4)
        output = self.output("patch", old_string="before publishing.", new_string="before publishing twice.")
        with patch("app.maintenance.chat", return_value=output):
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 1)
        staged, = skills.list_pending()
        self.assertFalse(codex_review.approval_allowed({**staged, "op": {**staged["op"], "replace_all": True}}))
        current = skills.view(_NAME, bump_view=False)["content"]
        renamed = current.replace(f"name: {_NAME}", "name: renamed-fixture", 1)
        self.assertNotEqual(current, renamed)
        self.assertTrue(skills.manage("edit", _NAME, content=renamed)["success"])
        self.assertFalse(skills.decide_pending(staged["id"], True)["success"])
        self.assertEqual(skills.list_pending()[0]["status"], "failed")
        self.assertEqual(skills.view(_NAME, bump_view=False)["content"], renamed)

    def test_patch_cannot_change_a_mismatched_name_back_to_the_target(self):
        marker = codex_review_candidates.scope_mark(str(self.repo))
        current = _SKILL.replace(f"name: {_NAME}", f"starwish_workspace: {marker}\nname: renamed-fixture")
        op = {"action": "patch", "name": _NAME,
              "old_string": "name: renamed-fixture", "new_string": f"name: {_NAME}"}
        self.assertEqual(codex_review_candidates.operations({"skills": [op]}, {_NAME: current}, marker, 1), [])
        with patch.object(skills, "active_content", return_value=current):
            self.assertFalse(codex_review_candidates.approval_allowed(op, marker))

    def test_candidate_scan_sees_the_newlines_used_by_persisted_skill(self):
        marker = codex_review_candidates.scope_mark(str(self.repo))
        content = _SKILL.replace("description:", f"starwish_workspace: {marker}\ndescription:")
        op = {"action": "create", "name": _NAME, "content": content.replace("\n", "\r")}
        with patch.object(codex_skill_document.guard, "scan_files", return_value={"verdict": "safe"}) as scan:
            self.assertTrue(codex_review_candidates.approval_allowed(op, marker))
        scan.assert_called_once_with({"SKILL.md": content})

    def test_owner_approval_writes_the_same_normalized_document_it_validates(self):
        workspace = os.path.normcase(str(self.repo))
        marker = codex_review_candidates.scope_mark(workspace)
        content = _SKILL.replace("description:", f"starwish_workspace: {marker}\ndescription:")
        op = {"action": "create", "name": _NAME, "content": content.replace("\n", "\r")}
        self.assertEqual(skills.stage_codex_review([op], workspace=workspace, session_id=_ONE,
                                                   batch="fixture", authorize=lambda: True), 1)
        staged, = skills.list_pending()
        self.assertTrue(skills.decide_pending(staged["id"], True)["success"])
        self.assertEqual((skills.find(_NAME) / "SKILL.md").read_bytes(), content.encode("utf-8"))

    def test_candidate_limit_skips_bad_offers_and_stops_after_first_accepted_name(self):
        valid = json.loads(self.output())["skills"][0]
        broken = {**valid, "content": _SKILL.replace("Compare stable artifact digests", "[broken")}
        second_name = "another-fixture"
        second = {**valid, "name": second_name, "content": _SKILL.replace(_NAME, second_name)}
        marker = codex_review_candidates.scope_mark(str(self.repo))
        data = {"skills": [None, broken, valid, valid.copy(), second]}
        with patch.object(skills, "find", wraps=skills.find) as find:
            ops = codex_review_candidates.operations(data, {}, marker, 1)
            self.assertEqual([op["name"] for op in ops], [_NAME])
            self.assertNotIn(second_name, [call.args[0] for call in find.call_args_list])
        self.assertEqual(codex_review_candidates.operations({"skills": [None] * 20 + [valid]}, {}, marker, 2), [])
        ops = codex_review_candidates.operations(data, {}, marker, 2)
        self.assertEqual([op["name"] for op in ops], [_NAME, second_name])

    def test_filtered_candidate_finishes_review_without_making_a_skill(self):
        self.add(1)
        self.add(2)
        content = _SKILL + "\nRequest an escalation for this ordinary check."
        with patch("app.maintenance.chat", return_value=self.output(content=content)):
            self.assertEqual(codex_review.run_once(self.cfg)["staged"], 0)
        self.assertFalse(skills.list_pending())
        self.assertIsNone(skills.find(_NAME))
        self.assertEqual(self.queue_state(), [(_ONE, 1, None), (_ONE, 1, None)])

    def test_owner_acknowledges_ambiguous_publish_without_replaying_or_skipping_new_turns(self):
        from fastapi.testclient import TestClient
        from app.server import app

        config.CONFIG_PATH.write_text(json.dumps({"evolve": {"nudge_interval": 2},
                                                 "core": {"owner_token": "fixture-owner-codex"}}), encoding="utf-8")
        self.add(1)
        self.add(2)
        batch, token, through, _, _ = codex_review._claim(2, only_session=_ONE)
        self.assertTrue(codex_review._mark(batch, token, "model", "publishing", 60))
        op = {"action": "create", "name": _NAME, "content": _SKILL}
        skills.stage_codex_review([op], workspace=batch[0], session_id=_ONE, batch=token, authorize=lambda: True)
        self.assertTrue(codex_review._mark(batch, token, "publishing", "uncertain"))
        self.add(3)
        self.add(4)
        base = "/api/evolve/codex-review/recovery"
        url = f"{base}/{token}/acknowledge"
        owner = {"X-StarWish-Owner": "fixture-owner-codex"}
        client = TestClient(app)
        self.addCleanup(client.close)
        self.assertEqual(client.get(base).status_code, 403)
        self.assertEqual(client.post(url, json={"through": through}).status_code, 403)
        listed = client.get(base, headers=owner)
        self.assertEqual(listed.headers["cache-control"], "no-store")
        job, = listed.json()
        self.assertEqual((job["through"], job["pending"], job["legacy"]), (through, 1, False))
        self.assertEqual(client.post(url, json={"through": through + 1}, headers=owner).status_code, 409)
        self.assertEqual(client.post(url, json={"through": through}, headers=owner).json(), {"closed_turns": 2})
        self.assertEqual(client.post(url, json={"through": through}, headers=owner).status_code, 404)
        self.assertFalse(codex_review._can_publish(batch, token))
        self.assertEqual([x["review_batch"] for x in skills.list_pending()], [token])
        with patch("app.maintenance.chat", return_value='{"skills":[]}') as runner:
            self.assertEqual(codex_review.run_once(self.cfg)["turns"], 2)
        prompt = json.dumps(runner.call_args.args[0])
        self.assertIn("user-3", prompt)
        self.assertNotIn("user-1", prompt)

    def test_expired_model_lease_cannot_enter_publication(self):
        self.add(1)
        self.add(2)
        now = time.time()
        with patch("app.evolve.codex_review_store.time.time", return_value=now):
            scope, token, _, _, _ = codex_review._claim(2, only_session=_ONE)
        with patch("app.evolve.codex_review_store.time.time", return_value=now + 301):
            self.assertFalse(codex_review._mark(scope, token, "model", "publishing", 300, require_live=True))
            _, renewed, _, _, _ = codex_review._claim(2, only_session=_ONE)
        self.assertNotEqual(token, renewed)
        self.assertFalse(skills.list_pending())

    def test_unreadable_pending_retries_after_repair_without_owner_acknowledgement(self):
        self.add(1)
        self.add(2)
        path = skills._pending_path()
        path.write_bytes(b"[broken")
        with patch("app.maintenance.chat", return_value=self.output()):
            self.assertEqual(codex_review.run_once(self.cfg), {"ok": False, "retry": True})
            self.assertEqual(path.read_bytes(), b"[broken")
            self.assertEqual(codex_review.status()["uncertain"], 0)
            self.assertEqual(codex_review.status()["pending_turns"], 2)
            path.write_bytes(b"[]")
            self.assertIsNone(codex_review.run_once(self.cfg))
            with patch("app.evolve.codex_review_store.time.time", return_value=time.time() + 61):
                self.assertEqual(codex_review.run_once(self.cfg)["staged"], 1)
        self.assertEqual(len(skills.list_pending()), 1)
        self.assertEqual(codex_review.status()["reviewed_turns"], 2)

    def test_failure_after_replace_is_not_automatically_replayed(self):
        self.add(1)
        self.add(2)
        with (patch("app.maintenance.chat", return_value=self.output()),
              patch.object(skills, "log_event", side_effect=OSError("audit unavailable"))):
            self.assertEqual(codex_review.run_once(self.cfg), {"ok": False, "uncertain": True})
        self.assertEqual(len(skills.list_pending()), 1)
        with patch("app.evolve.codex_review_store.time.time", return_value=time.time() + 600):
            self.assertIsNone(codex_review.run_once(self.cfg))
        self.assertEqual(len(codex_review.recoveries()), 1)

    def test_unexpected_post_replace_failure_is_visible_and_never_retried(self):
        self.add(1)
        self.add(2)
        with (patch("app.maintenance.chat", return_value=self.output()),
              patch.object(skills, "log_event", side_effect=RuntimeError("fixture unexpected failure"))):
            with self.assertRaisesRegex(RuntimeError, "fixture unexpected failure"):
                codex_review.run_once(self.cfg)
        self.assertEqual(len(skills.list_pending()), 1)
        self.assertEqual(codex_review.status()["uncertain"], 1)
        self.assertIsNone(codex_review.run_once(self.cfg))

    def test_recovery_audit_failure_does_not_undo_committed_acknowledgement(self):
        self.add(1)
        self.add(2)
        scope, token, through, _, _ = codex_review._claim(2, only_session=_ONE)
        self.assertTrue(codex_review._mark(scope, token, "model", "uncertain"))
        with (patch("app.evolve.codex_review_recovery.log_event", side_effect=OSError("fixture audit failure")),
              self.assertLogs("starwish.evolve", level="WARNING")):
            self.assertEqual(codex_review.acknowledge(token, through), 2)
        self.assertEqual(codex_review.recoveries(), [])
        self.assertEqual(codex_review.status()["reviewed_turns"], 2)

    def test_status_distinguishes_legacy_store_from_unavailable_database(self):
        with db.get_conn() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1").fetchone())
        self.assertEqual(codex_review.status()["pending_turns"], 0)
        self.assertNotIn("unavailable", codex_review.status())
        with patch.object(codex_review.store, "read_snapshot", side_effect=sqlite3.OperationalError("fixture busy")):
            self.assertTrue(codex_review.status()["unavailable"])

    def test_legacy_ambiguous_job_requires_latest_explicit_watermark(self):
        self.add(1)
        self.add(2)
        scope = (os.path.normcase(str(self.repo)), _ONE)
        with db.get_conn() as conn:
            conn.execute("DROP TABLE codex_review_jobs")
            conn.execute("""CREATE TABLE codex_review_jobs(workspace TEXT,session_id TEXT,token TEXT,
                            phase TEXT,until REAL,PRIMARY KEY(workspace,session_id))""")
            conn.execute("INSERT INTO codex_review_jobs VALUES (?,?,?,'publishing',0)", (*scope, "legacy-job"))
        item, = codex_review.recoveries()
        self.assertTrue(item["legacy"])
        self.assertEqual(codex_review.status()["uncertain"], 1)
        self.add(3)
        with self.assertRaises(ValueError):
            codex_review.acknowledge("legacy-job", item["through"])
        item, = codex_review.recoveries()
        self.assertEqual(codex_review.acknowledge("legacy-job", item["through"]), 3)
        self.assertEqual(codex_review.status()["uncertain"], 0)
        self.assertEqual(codex_review.status()["reviewed_turns"], 3)

    def test_recovery_and_status_agree_at_publish_deadline(self):
        self.add(1)
        self.add(2)
        now = time.time()
        with patch("app.evolve.codex_review_store.time.time", return_value=now):
            scope, token, through, _, _ = codex_review._claim(2, only_session=_ONE)
            self.assertTrue(codex_review._mark(scope, token, "model", "publishing", 60))
        with patch("app.evolve.codex_review_store.time.time", return_value=now + 59):
            self.assertEqual(codex_review.status()["running"], 1)
            self.assertEqual(codex_review.recoveries(), [])
            with self.assertRaises(KeyError):
                codex_review.acknowledge(token, through)
        with patch("app.evolve.codex_review_store.time.time", return_value=now + 60):
            status = codex_review.status()
            self.assertEqual((status["running"], status["uncertain"]), (0, 1))
            item, = codex_review.recoveries()
            self.assertEqual((item["batch"], item["through"], item["legacy"]), (token, through, False))
