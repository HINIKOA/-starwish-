import concurrent.futures
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import config
from app.evolve import skills
from app.evolve.skill_format import parse_frontmatter, validate_content
from app.evolve.skill_snapshots import RestorePlan
from app.evolve.skill_storage import atomic_write
from app.evolve.skill_usage import UsageStore
from app.server import app


TOKEN = "fixture-review-owner"
PENDING = "/api/skills/pending"
OWNER = {"X-StarWish-Owner": TOKEN}


def sample(name):
    return f"---\nname: {name}\ndescription: Document a fictional checklist\n---\n# Checklist\nKeep the original sample.\n"


class SkillFormatTest(unittest.TestCase):
    def test_atomic_write_preserves_original_failure_if_temporary_cleanup_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "queue.json"
            target.write_bytes(b"original")
            hook = Mock(side_effect=RuntimeError("fixture before replace"))
            with (patch.object(Path, "unlink", side_effect=PermissionError("fixture cleanup")),
                  self.assertLogs("starwish.evolve", level="WARNING"),
                  self.assertRaisesRegex(RuntimeError, "fixture before replace")):
                atomic_write(target, b"replacement", before_replace=hook)
            self.assertEqual(target.read_bytes(), b"original")

    def test_no_yaml_dependency_allows_simple_frontmatter(self):
        with patch.dict(sys.modules, {"yaml": None}):
            self.assertEqual(validate_content(sample("fixture"))["name"], "fixture")

    def test_parser_rejects_malformed_yaml_without_reinterpreting_fields(self):
        for head in ("---invalid", "---\nname: fixture\ndescription: [unterminated",
                     "---\nname: fixture\ndescription: 2026-99-99"):
            with self.subTest(head=head):
                invalid = f"{head}\n---\nBody\n"
                self.assertEqual(parse_frontmatter(invalid)[0], {})
                with self.assertRaises(skills.SkillError):
                    validate_content(invalid)

    def test_frontmatter_handles_bom_crlf_and_indented_literal_delimiter(self):
        text = "\ufeff---\r\nname: fixture\r\ndescription: |\r\n  first\r\n  ---\r\n---\r\nBody\r\n"
        fields, body = parse_frontmatter(text)
        self.assertEqual(fields["description"], "first\n---\n")
        self.assertEqual(body, "Body\r\n")


class SkillApprovalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="starwish-skill-approval-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.assertNotEqual(root.resolve(), config.SOUL_DIR.resolve())
        self.events = root / "events.jsonl"
        paths = patch.multiple(
            config, SOUL_DIR=root, CONFIG_PATH=root / "config.json", EVENTS_PATH=self.events,
            ARCHIVE_DIR=root / "archive", SNAPSHOT_DIR=root / "snapshots", _master_passphrase=None,
        )
        paths.start()
        self.addCleanup(paths.stop)
        self.write_config(core={"owner_token": TOKEN}, evolve={"approval": "always"})
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def write_config(self, **data):
        config.CONFIG_PATH.write_text(json.dumps(data), encoding="utf-8")

    def stage(self, name="pending-sample"):
        result = skills.manage("create", name, content=sample(name), source="review", trust="agent-created")
        self.assertTrue(result.get("staged"))
        return result["pending_id"]

    def events_of(self, kind):
        return [event for line in self.events.read_text("utf-8").splitlines()
                if (event := json.loads(line))["type"] == kind]

    def test_unreadable_pending_queue_blocks_writes_without_replacing_original(self):
        path = config.SOUL_DIR / "skills" / ".pending.json"
        path.parent.mkdir(exist_ok=True)
        for raw in (b'[{"broken":', b'{"not": "a queue"}', b'[null]'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaises(skills.SkillError):
                    self.stage()
                self.assertEqual(path.read_bytes(), raw)
                self.assertIsNone(skills.stats()["pending"])

    def test_invalid_records_and_duplicate_ids_preserve_queue(self):
        path = skills._pending_path()
        record = {"id": "same-id", "source": "review", "op": {"action": "create", "name": "fixture"}}
        for records in ([{"id": "incomplete"}], [record, {**record, "source": "review:codex"}],
                        [{**record, "status": "applyng"}]):
            with self.subTest(records=records):
                original = json.dumps(records).encode("utf-8")
                path.write_bytes(original)
                with self.assertRaises(skills.SkillError):
                    skills.decide_pending("same-id", True)
                with self.assertRaises(skills.SkillError):
                    self.stage()
                self.assertEqual(path.read_bytes(), original)

    def test_scoped_batch_stages_duplicate_operation_only_once(self):
        op = {"action": "create", "name": "duplicate-fixture", "content": sample("duplicate-fixture")}
        path = skills._pending_path()

        def before_replace():
            self.assertFalse(path.exists())

        self.assertEqual(skills.stage_codex_review(
            [op, op.copy()], workspace="fixture", session_id="one", batch="first",
            authorize=lambda: True, before_replace=before_replace,
        ), 1)
        record, = skills.list_pending()
        self.assertEqual((record["review_batch"], record["op"]), ("first", op))
        self.assertEqual(skills.stage_codex_review(
            [op], workspace="fixture", session_id="two", batch="second", authorize=lambda: True,
        ), 0)
        self.assertEqual(skills.list_pending(), [record])

    def test_patch_scans_candidate_before_touching_live_skill(self):
        self.write_config(core={"owner_token": TOKEN}, evolve={"approval": "auto"})
        name = "preflight-patch"
        original = sample(name)
        self.assertTrue(skills.manage("create", name, content=original)["success"])
        path = skills.find(name) / "SKILL.md"
        previous = path.read_bytes()
        replacement = "Keep the revised sample."

        def inspect(candidate):
            self.assertEqual(path.read_bytes(), previous)
            self.assertIn(replacement, candidate["SKILL.md"])
            return {"verdict": "dangerous", "findings": []}

        with patch.object(skills.guard, "scan_files", side_effect=inspect):
            result = skills.manage("patch", name, old_string="Keep the original sample.",
                                   new_string=replacement, trust="agent-created", source="review")
            self.assertTrue(result["staged"])
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(len(self.events_of("skill_change")), 1)
            approved = self.client.post(f"{PENDING}/{result['pending_id']}/approve", headers=OWNER)
        self.assertEqual(approved.status_code, 200)
        self.assertIn(replacement, path.read_text("utf-8"))
        _, applied = self.events_of("skill_change")
        self.assertEqual(applied["before"]["SKILL.md"], original)
        self.assertIn(replacement, applied["after"]["SKILL.md"])
        self.assertEqual(applied["source"], "approve")

    def test_staged_create_preserves_preexisting_auxiliary_files(self):
        self.write_config(core={"owner_token": TOKEN}, evolve={"approval": "auto"})
        name = "preflight-create"
        path = skills.skills_dir() / name / "references" / "example.txt"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"unrelated auxiliary material")
        with patch.object(skills.guard, "scan_files", return_value={"verdict": "dangerous", "findings": []}) as scan:
            result = skills.manage("create", name, content=sample(name), trust="agent-created", source="review")
        self.assertTrue(result["staged"])
        self.assertFalse((path.parent.parent / "SKILL.md").exists())
        self.assertEqual(path.read_bytes(), b"unrelated auxiliary material")
        self.assertIn("references/example.txt", scan.call_args.args[0])

    def test_pending_contents_and_decisions_require_owner(self):
        pid = self.stage()
        for headers in ({}, {"X-StarWish-Owner": "wrong"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get(PENDING, headers=headers).status_code, 403)
                for action in ("approve", "reject"):
                    self.assertEqual(self.client.post(f"{PENDING}/{pid}/{action}", headers=headers).status_code, 403)
        response = self.client.get(PENDING, headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual([x["id"] for x in response.json()], [pid])
        self.assertIsNone(skills.find("pending-sample"))
        self.assertEqual(self.client.post(f"{PENDING}/{pid}/reject", headers=OWNER).status_code, 200)
        self.assertEqual(skills.list_pending(), [])
        self.assertIsNone(skills.find("pending-sample"))

    def test_damaged_history_lines_do_not_hide_valid_revisions(self):
        name = "history-fixture"
        first = skills.manage("create", name, content=sample(name))
        with self.events.open("ab") as stream:
            stream.write(b'{"type":"skill_change","name":"history-fixture","before":[],"after":null}\n')
            stream.write(b'{"type":"skill_change","name":"\xff"}\n')
        second = skills.manage("edit", name, content=sample(name) + "New step.\n")
        self.assertEqual([event["rev"] for event in skills.history(name)], [second["rev"], first["rev"]])
        self.assertEqual(skills.find_revision(name, first["rev"])["action"], "create")

    def test_skill_files_require_supported_relative_paths(self):
        name = "relative-fixture"
        self.assertTrue(skills.manage("create", name, content=sample(name))["success"])
        for path in ("/references/notes.md", "references/../SKILL.md", "C:/references/notes.md",
                     "references/notes.md:extra", "references/NUL.txt"):
            with self.subTest(path=path):
                result = skills.manage("write_file", name, file_path=path, file_content="Fixture notes")
                self.assertFalse(result["success"])
        self.assertTrue(skills.manage("write_file", name, file_path="references/notes.md",
                                      file_content="Fixture notes")["success"])
        self.assertEqual(skills.read_file(name, "references/notes.md"), "Fixture notes")
        self.assertEqual([e["action"] for e in self.events_of("skill_change")], ["create", "write_file"])

    def test_invalid_rollback_mode_does_not_write_files_or_history(self):
        name = "rollback-mode"
        created = skills.manage("create", name, content=sample(name))
        current = sample(name) + "Keep the current revision.\n"
        self.assertTrue(skills.manage("edit", name, content=current)["success"])
        body = {"rev": created["rev"], "mode": "udno", "confirm": True}
        response = self.client.post(f"/api/skills/{name}/rollback", headers=OWNER, json=body)
        self.assertEqual(response.status_code, 422)
        with self.assertRaises(skills.SkillError):
            skills.rollback(name, created["rev"], mode="udno")
        self.assertEqual(skills.view(name, bump_view=False)["content"], current)
        self.assertEqual([event["action"] for event in self.events_of("skill_change")], ["create", "edit"])

    def test_invalid_rollback_does_not_change_skill_or_auxiliary_file(self):
        name = "preflight-rollback"
        original = sample(name)
        self.assertTrue(skills.manage("create", name, content=original)["success"])
        directory = skills.find(name)
        auxiliary = directory / "references" / "keep.txt"
        auxiliary.parent.mkdir()
        auxiliary.write_text("keep", encoding="utf-8")
        bad = {"rev": 1, "after": {"SKILL.md": "missing YAML header"}}
        with patch.object(skills, "find_revision", return_value=bad):
            with self.assertRaises(skills.SkillError):
                skills.rollback(name, 1)
        self.assertEqual((directory / "SKILL.md").read_text("utf-8"), original)
        self.assertEqual(auxiliary.read_text("utf-8"), "keep")

    def test_archived_rollback_rejects_an_occupied_destination_before_writes(self):
        name = "archive-rollback-conflict"
        original = sample(name)
        self.assertTrue(skills.manage("create", name, content=original)["success"])
        self.assertTrue(skills.manage("archive", name)["success"])
        archived = skills.find(name, include_archived=True)
        occupied = skills.skills_dir() / name
        occupied.mkdir()
        (occupied / "keep.txt").write_text("destination", encoding="utf-8")
        desired = {"after": {"SKILL.md": original.replace("original", "previous")}}

        with patch.object(skills, "find_revision", return_value=desired), patch.object(skills, "atomic_write") as write:
            result = skills.rollback(name, 1)

        self.assertFalse(result["success"])
        write.assert_not_called()
        self.assertEqual((archived / "SKILL.md").read_text("utf-8"), original)
        self.assertEqual((occupied / "keep.txt").read_text("utf-8"), "destination")

    def test_archived_rollback_second_write_failure_restores_original_bytes(self):
        name = "archive-rollback-write"
        original = sample(name)
        self.assertTrue(skills.manage("create", name, content=original)["success"])
        self.assertTrue(skills.manage("archive", name)["success"])
        archived = skills.find(name, include_archived=True)
        skill_file = archived / "SKILL.md"
        before = original.replace("\n", "\r\n").encode("utf-8")
        skill_file.write_bytes(before)
        desired = {"after": {"SKILL.md": original.replace("original", "previous"),
                              "references/second.txt": "new"}}
        write = skills.atomic_write

        def fail_second(path, text):
            if path.name == "second.txt":
                raise OSError("fixture second write")
            write(path, text)

        with patch.object(skills, "find_revision", return_value=desired), \
             patch.object(skills, "atomic_write", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "fixture second write"):
                skills.rollback(name, 1)

        self.assertIsNone(skills.find(name))
        self.assertEqual(skill_file.read_bytes(), before)
        self.assertFalse((archived / "references" / "second.txt").exists())

    def test_rollback_history_write_failure_identifies_applied_contents(self):
        name = "rollback-history-write"
        original = sample(name)
        created = skills.manage("create", name, content=original)
        self.assertTrue(created["success"])
        self.assertTrue(skills.manage("edit", name, content=original.replace("original", "current"))["success"])

        with patch.object(skills, "log_event", side_effect=OSError("fixture history write")):
            result = skills.rollback(name, created["rev"])

        self.assertFalse(result["success"])
        self.assertTrue(result["applied"])
        self.assertFalse(result["history_confirmed"])
        self.assertEqual((skills.find(name) / "SKILL.md").read_text("utf-8"), original)
        self.assertNotIn("rollback", [event["action"] for event in self.events_of("skill_change")])

    def test_restore_plan_rechecks_all_targets_before_any_write(self):
        name = "rollback-path-recheck"
        original = sample(name)
        self.assertTrue(skills.manage("create", name, content=original)["success"])
        directory = skills.find(name)
        desired = {"SKILL.md": original.replace("original", "previous"), "references/next.txt": "next"}
        plan = RestorePlan.prepare(directory, desired)
        (directory / "references" / "next.txt").mkdir(parents=True)
        write = Mock()

        with self.assertRaises(skills.SkillError):
            plan.apply(write)

        write.assert_not_called()
        self.assertEqual((directory / "SKILL.md").read_text("utf-8"), original)

    def test_usage_writers_with_independent_process_locks_keep_counts_and_revisions(self):
        name = "counter-fixture"
        first = UsageStore(skills._usage_path, threading.RLock())
        second = UsageStore(skills._usage_path, threading.RLock())
        start = threading.Barrier(2)

        def update(store):
            start.wait(timeout=5)
            revisions = []
            for _ in range(3):
                store.bump(name, "views")
                revisions.append(store.reserve_revision(name))
            return revisions

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(update, store) for store in (first, second)]
            revisions = [rev for job in jobs for rev in job.result(timeout=20)]
        self.assertCountEqual(revisions, range(1, 7))
        self.assertEqual(first.read()[name]["views"], 6)
        self.assertEqual(second.read()[name]["rev"], 6)

    def test_relevance_formats_only_retained_skills_without_changing_ranking(self):
        for name in ("alpha-fixture", "bravo-fixture"):
            self.assertTrue(skills.manage("create", name, content=sample(name))["success"])
        expected = skills.relevant("checklist", k=2)
        self.assertEqual(len(expected), 2)
        with patch("app.evolve.skill_catalog.estimate_tokens", return_value=99) as estimate:
            [(score, first)] = skills.relevant("checklist", k=1)
        estimate.assert_called_once()
        self.assertEqual((score, first["name"]), (expected[0][0], expected[0][1]["name"]))
        self.assertNotIn("content", first)

    def test_scoped_catalog_does_not_bypass_first_record_for_duplicate_names(self):
        directory = skills.skills_dir()
        for branch, marker in (("a", "other"), ("b", "wanted")):
            path = directory / branch / "duplicate" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(sample("duplicate").replace("description:", f"starwish_workspace: {marker}\ndescription:"),
                            encoding="utf-8")
        with patch("app.evolve.skill_catalog.estimate_tokens") as estimate:
            result = skills.scoped_contents("starwish_workspace", "wanted", limit=4, max_chars=3000)
        self.assertEqual(result, {})
        estimate.assert_not_called()

    def test_archive_collision_preserves_both_directories(self):
        name = "archive-collision"
        self.assertTrue(skills.manage("create", name, content=sample(name))["success"])
        live = skills.find(name)
        previous = skills.archive_dir() / name
        previous.mkdir()
        (previous / "keep.txt").write_text("old archive", encoding="utf-8")
        result = skills.manage("archive", name)
        self.assertFalse(result["success"])
        self.assertTrue((live / "SKILL.md").is_file())
        self.assertEqual((previous / "keep.txt").read_text("utf-8"), "old archive")

    def test_qualified_archive_keeps_owner_approval_under_auto_policy(self):
        self.write_config(core={"owner_token": TOKEN}, evolve={"approval": "auto"})
        name = "qualified-archive"
        self.assertTrue(skills.manage("create", name, category="category", content=sample(name))["success"])
        result = skills.manage("delete", f"category/{name}", trust="agent-created", source="review")
        self.assertTrue(result["staged"])
        self.assertIsNotNone(skills.find(name))
        self.assertTrue(skills.decide_pending(result["pending_id"], True)["success"])
        self.assertIsNone(skills.find(name))

    def test_remove_auxiliary_directory_fails_before_history_or_mutation(self):
        name = "remove-folder-fixture"
        self.assertTrue(skills.manage("create", name, content=sample(name))["success"])
        folder = skills.find(name) / "references" / "folder"
        folder.mkdir(parents=True)
        (folder / "keep.txt").write_text("keep", "utf-8")
        before = self.events_of("skill_change")
        self.assertFalse(skills.manage("remove_file", name, file_path="references/folder")["success"])
        self.assertEqual((folder / "keep.txt").read_text("utf-8"), "keep")
        self.assertEqual(self.events_of("skill_change"), before)

    def test_protected_settings_cannot_remove_approval_or_reassign_owner(self):
        for body in ({"core": {"owner_token": ""}}, {"core": {"owner_token": "other"}},
                     {"evolve": {"approval": "auto"}}):
            self.assertEqual(self.client.put("/api/settings", json=body).status_code, 403)
        self.assertEqual(self.client.put("/api/settings", json={"core": None}).status_code, 403)
        self.assertEqual(self.client.put("/api/settings", headers=OWNER, json={"core": None}).status_code, 400)
        self.assertEqual(config.load_config()["core"]["owner_token"], TOKEN)
        self.assertEqual(config.load_config()["evolve"]["approval"], "always")
        response = self.client.put("/api/settings", headers=OWNER, json={"evolve": {"nudge_interval": 12}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(config.load_config()["evolve"]["nudge_interval"], 12)

    def test_locked_owner_token_does_not_fall_back_to_loopback(self):
        pid = self.stage()
        self.write_config(core={"owner_token": "enc:fixture"}, secrets_encrypted=True)
        self.assertEqual(self.client.get(PENDING).status_code, 403)
        self.assertEqual(self.client.post(f"{PENDING}/{pid}/approve", headers=OWNER).status_code, 403)
        self.assertEqual([x["id"] for x in skills.list_pending()], [pid])

    def test_failed_apply_retains_item_and_can_retry_when_corrected(self):
        name = "stale-review-sample"
        self.assertTrue(skills.manage("create", name, content=sample(name))["success"])
        staged = skills.manage("patch", name, old_string="Blue paper binds the test notebook.",
                               new_string="Green paper binds the test notebook.",
                               source="review", trust="agent-created")
        pid = staged["pending_id"]
        action = f"{PENDING}/{pid}/approve"
        self.assertEqual(self.client.post(action, headers=OWNER).status_code, 409)
        record, = self.client.get(PENDING, headers=OWNER).json()
        self.assertEqual((record["id"], record["status"]), (pid, "failed"))
        self.assertTrue(record["last_error"])
        self.assertEqual(self.events_of("skill_pending_approve"), [])
        self.assertNotIn("Green paper", skills.view(name, bump_view=False)["content"])
        self.assertTrue(skills.manage("edit", name, content=sample(name) + "Blue paper binds the test notebook.\n")["success"])
        self.assertEqual(self.client.post(action, headers=OWNER).status_code, 200)
        self.assertIn("Green paper", skills.view(name, bump_view=False)["content"])
        self.assertEqual(skills.list_pending(), [])
        self.assertEqual(len(self.events_of("skill_pending_approve")), 1)

    def test_parallel_same_decision_applies_once(self):
        pid = self.stage()
        start = threading.Barrier(2)

        def approve():
            start.wait(timeout=5)
            return self.client.post(f"{PENDING}/{pid}/approve", headers=OWNER).status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(approve) for _ in range(2)]
            self.assertCountEqual([x.result(timeout=10) for x in results], [200, 404])
        self.assertEqual(len(self.events_of("skill_pending_approve")), 1)
        self.assertEqual(len(self.events_of("skill_change")), 1)
        self.assertTrue(skills.find("pending-sample"))

    def test_pending_list_takes_the_writer_file_lock_before_opening_queue(self):
        pid = self.stage()
        path = skills._pending_path()
        order = Mock()
        with patch("app.evolve.skill_pending.file_lock") as lock:
            with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
                order.attach_mock(lock, "lock")
                order.attach_mock(read, "read")
                self.assertEqual([item["id"] for item in skills.list_pending()], [pid])
        self.assertEqual([entry[0] for entry in order.mock_calls if entry[0] in ("lock", "read")],
                         ["lock", "read"])
        lock.assert_called_once_with(path.with_suffix(".lock"))

    def test_successful_apply_with_queue_write_failure_reports_partial_result(self):
        pid = self.stage()
        action = f"{PENDING}/{pid}/approve"
        write = skills._pending.write

        def fail_on_removal(records, **kwargs):
            if not records:
                raise OSError("queue replacement blocked")
            return write(records, **kwargs)

        with patch.object(skills._pending, "write", side_effect=fail_on_removal):
            response = self.client.post(action, headers=OWNER)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json()["applied"])
        self.assertFalse(response.json()["queue_confirmed"])
        self.assertEqual(skills.list_pending()[0]["status"], "applying")
        self.assertEqual(self.client.post(action, headers=OWNER).status_code, 409)
        self.assertEqual(len(self.events_of("skill_change")), 1)
        self.assertEqual(self.events_of("skill_pending_approve"), [])

    def test_successful_queue_removal_reports_unconfirmed_audit_without_replay(self):
        pid = self.stage()
        action = f"{PENDING}/{pid}/approve"
        audit = skills.log_event

        def fail_on_approve(kind, **data):
            if kind == "skill_pending_approve":
                raise OSError("audit unavailable")
            return audit(kind, **data)

        with patch.object(skills, "log_event", side_effect=fail_on_approve):
            response = self.client.post(action, headers=OWNER)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["audit_confirmed"])
        self.assertEqual(skills.list_pending(), [])
        self.assertEqual(self.client.post(action, headers=OWNER).status_code, 404)
        self.assertEqual(len(self.events_of("skill_change")), 1)

    def test_unexpected_apply_error_surfaces_without_unlocking_replay(self):
        pid = self.stage()
        with patch.object(skills, "manage", side_effect=RuntimeError("unexpected bug")) as apply:
            with self.assertRaisesRegex(RuntimeError, "unexpected bug"):
                skills.decide_pending(pid, True)
            self.assertEqual(skills.list_pending()[0]["status"], "applying")
            self.assertFalse(skills.decide_pending(pid, True)["success"])
            apply.assert_called_once()

    def test_uncertain_apply_blocks_automatic_replay(self):
        pid = self.stage()
        action = f"{PENDING}/{pid}/approve"
        with patch.object(skills, "manage", side_effect=OSError("interrupted after write")) as apply:
            self.assertEqual(self.client.post(action, headers=OWNER).status_code, 409)
            self.assertEqual(skills.list_pending()[0]["status"], "applying")
            self.assertEqual(self.client.post(action, headers=OWNER).status_code, 409)
            self.assertEqual(apply.call_count, 1)
        self.assertEqual(self.events_of("skill_pending_approve"), [])
        self.assertEqual(self.client.post(f"{PENDING}/{pid}/reject", headers=OWNER).status_code, 200)
