"""Regression tests for concurrent storage, archive publication, and sync."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing
from unittest.mock import patch

from app import archive, config, core, datasync, db, events_io, star_audit, stars, sync
from app.evolve.skill_storage import atomic_write


REPO = Path(__file__).resolve().parents[1]


def delta(*rows, until=20, sections=None):
    return {"format": "starwish-delta-1", "until": until,
            "stars": list(rows), "core": {"rev": 7, "sections": sections} if sections else {}}


def star(uid, **fields):
    return {"uid": uid, "content": uid, "created_at": 10, "updated_at": 20, **fields}


class DataBatchTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="starwish-data-batch-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.root = self.root / "soul"
        self.paths = patch.multiple(
            config, SOUL_DIR=self.root, DB_PATH=self.root / "soul.db",
            CONFIG_PATH=self.root / "config.json", CORE_JSON=self.root / "core.json",
            CORE_MD=self.root / "core.md", STATE_PATH=self.root / "state.json",
            EVENTS_PATH=self.root / "events.jsonl", ARCHIVE_DIR=self.root / "archive",
            SNAPSHOT_DIR=self.root / "snapshots",
        )
        self.paths.start()
        self.addCleanup(self.paths.stop)
        config.update_config({"memory": {"semantic": False, "fuse_auto": False},
                              "embed": {"auto_download": False}})

    def counts(self):
        with db.get_conn() as conn:
            return (conn.execute("SELECT COUNT(*) FROM stars").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0])

    def test_nested_stats_does_not_commit_or_rollback(self):
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO stars(content,created_at) VALUES ('temporary star',10)")
            self.assertEqual(db.active_memory_tokens(conn), db.estimate_tokens("temporary star"))
            self.assertTrue(conn.in_transaction)
            conn.rollback()
        self.assertEqual(self.counts(), (0, 0))

    def test_delta_rolls_back_every_row_and_core_proposal_on_failure(self):
        payload = delta(star("first"), star("second"), sections={"identity": "incoming core"})
        real_index = stars._index

        def fail_if_second(conn, sid, content, summary, tags):
            if content == "second":
                raise sqlite3.OperationalError("synthetic write failure")
            return real_index(conn, sid, content, summary, tags)

        with patch.object(stars, "_index", side_effect=fail_if_second):
            with self.assertRaises(sqlite3.OperationalError):
                datasync.import_delta(payload)
        self.assertEqual(self.counts(), (0, 0))

        with patch.object(core, "create_proposal", side_effect=sqlite3.OperationalError("proposal write failure")):
            with self.assertRaises(sqlite3.OperationalError):
                datasync.import_delta(payload)
        self.assertEqual(self.counts(), (0, 0))

        result = datasync.import_delta(payload)
        self.assertEqual((result["added"], result["core"]), (2, "proposed"))
        self.assertEqual(self.counts(), (2, 1))
        self.assertEqual(datasync.import_delta(payload)["skipped"], 2)
        self.assertEqual(self.counts(), (2, 1))

    def test_delta_repairs_bad_tags_without_losing_other_stars(self):
        result = datasync.import_delta(delta(star("first", tags="{ broken"), star("second", tags='["valid"]')))
        self.assertEqual((result["added"], result["repaired_tags"]), (2, 1))
        with db.get_conn() as conn:
            values = {row["uid"]: json.loads(row["tags"]) for row in conn.execute("SELECT uid,tags FROM stars")}
        self.assertEqual(values, {"first": [], "second": ["valid"]})
        self.assertEqual([item["repaired_tags"] for item in db.read_events()
                          if item["type"] == "sync_import"], [1])

    def test_cloud_pull_failed_batch_and_stale_reply_do_not_move_cursor(self):
        config.update_config({"data": {"cloud_url": "https://sync.example.test", "cloud_token": "fixture-secret"}})
        config.update_state(cloud_pull_since=15)
        with patch.object(datasync.requests.Session, "request", autospec=True) as http:
            response = http.return_value
            response.status_code = 200
            response.json.return_value = delta(star("incoming"), until=20)
            with patch.object(stars, "_index", side_effect=sqlite3.OperationalError("synthetic write failure")):
                with self.assertRaises(sqlite3.OperationalError):
                    datasync.cloud_pull()
            self.assertEqual(config.load_state()["cloud_pull_since"], 15)
            self.assertEqual(self.counts(), (0, 0))
            self.assertEqual(datasync.cloud_pull()["added"], 1)
            self.assertEqual(config.load_state()["cloud_pull_since"], 20)
            self.assertFalse(http.call_args.kwargs["allow_redirects"])
            self.assertFalse(http.call_args.args[0].trust_env)
            response.json.return_value = delta(until=17)
            datasync.cloud_pull()
            self.assertEqual(config.load_state()["cloud_pull_since"], 20)

    def test_cloud_validation_blocks_cleartext_and_unregistered_target_before_requests(self):
        config.update_config({"data": {"cloud_url": "http://sync.example.test", "cloud_token": "fixture-secret"}})
        with patch.object(datasync.requests.Session, "request", autospec=True) as http:
            for method in (datasync.cloud_check, datasync.cloud_pull, datasync.cloud_push):
                with self.subTest(method=method.__name__), self.assertRaises(ValueError):
                    method()
            http.assert_not_called()
            config.update_config({"data": {"cloud_url": "https://sync.example.test"}})
            with self.assertRaises(ValueError):
                datasync.cloud_check("https://unregistered.example.test", "fixture-secret")
            http.assert_not_called()

    def test_cloud_check_does_not_send_token_after_redirect(self):
        config.update_config({"data": {"cloud_url": "https://sync.example.test", "cloud_token": "fixture-secret"}})
        with patch.object(datasync.requests.Session, "request", autospec=True) as get:
            get.return_value.status_code = 307
            with self.assertRaises(RuntimeError):
                datasync.cloud_check()
            get.assert_called_once()
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertNotIn("Authorization", get.call_args.kwargs.get("headers", {}))

    def test_reset_drops_pending_star_audit_but_keeps_safety_snapshot(self):
        with patch.object(events_io, "_append", side_effect=PermissionError("temporary audit outage")):
            created = stars.add_star("erase this pending event", classify=False)
        self.assertTrue(created["audit_pending"])
        result = datasync.reset_data()
        self.assertTrue((config.SNAPSHOT_DIR / result["safety_snapshot"]).is_file())
        self.assertTrue(star_audit.recover_pending())
        self.assertEqual(self.counts(), (0, 0))
        self.assertFalse(any(e["type"] == "star_add" for e in db.read_events()))

    def test_legacy_audit_migration_preserves_pending_rows_and_sequence(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            conn.executescript("""CREATE TABLE star_add_audit (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                operation_id TEXT NOT NULL UNIQUE,
                star_id INTEGER NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                attempted INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO star_add_audit VALUES (7,'pending',3,'{}',1);
            INSERT INTO star_add_audit VALUES (99,'sent',4,'{}',1);
            DELETE FROM star_add_audit WHERE seq=99;
            """)
        db.init_db(force=True)
        with db.get_conn() as conn:
            self.assertEqual(tuple(conn.execute("SELECT * FROM star_add_audit").fetchone()), (7, "pending", 3, "{}", 1))
            newer = conn.execute("""INSERT INTO star_add_audit(operation_id,star_id,payload)
                                    VALUES ('second',3,'{}')""")
            self.assertGreater(newer.lastrowid, 99)

    def test_operational_locks_are_neither_snapshotted_nor_restored(self):
        locks = (".star-add-audit.lock", ".archive.lock", ".cloud.lock", ".webdav.lock", "soul.schema.lock")
        for name in locks:
            (self.root / name).write_text("local", encoding="utf8")
        with zipfile.ZipFile(io.BytesIO(sync.build_zip_bytes())) as backup:
            self.assertFalse(set(locks).intersection(backup.namelist()))
        previous = io.BytesIO()
        with zipfile.ZipFile(previous, "w") as backup:
            backup.writestr("core.json", "{}")
            for name in locks:
                backup.writestr(name, "earlier machine")
        self.assertTrue(sync.restore_bytes(previous.getvalue())["ok"])
        self.assertTrue(all((self.root / name).read_text("utf8") == "local" for name in locks))

    def test_webdav_keeps_same_second_delta_files_separate(self):
        config.update_config({"webdav": {"url": "https://dav.example.test"}})
        first = delta(star("row-a")) | {"core": {"rev": 1}}
        second = delta(star("row-b")) | {"core": {"rev": 2}}
        with patch.object(datasync, "export_delta", side_effect=[first, second]), patch.object(datasync, "_delta_dav") as dav:
            a = datasync.webdav_incremental()
            b = datasync.webdav_incremental()
        self.assertNotEqual(a["name"], b["name"])
        self.assertEqual([call.args[0] for call in dav.return_value.put.call_args_list], [a["name"], b["name"]])

    @unittest.skipUnless(os.name == "nt", "requires a Windows deny-delete open handle")
    def test_skill_atomic_write_waits_for_short_windows_share_lock(self):
        import ctypes
        from ctypes import wintypes

        target = self.root / "fixture.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("old", encoding="utf8")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        open_file.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL
        ready = threading.Event()
        replacing = threading.Event()

        def holder():
            handle = open_file(str(target), 0x80000000, 0x3, None, 3, 0, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                ready.set()
                if not replacing.wait(5):
                    raise TimeoutError("test replacement never started")
                time.sleep(0.12)
            finally:
                close(handle)

        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(holder)
            self.assertTrue(ready.wait(5))
            atomic_write(target, "new", before_replace=replacing.set)
            task.result(timeout=5)
        self.assertEqual(target.read_text("utf8"), "new")

    def race(self, code, n=6):
        gate = self.root.parent / "go"
        env = dict(os.environ, STARWISH_SOUL_DIR=str(self.root), STARWISH_TEST_SOURCE=str(REPO))
        bootstrap = """import pathlib, sys, os, time
sys.path.insert(0, os.environ['STARWISH_TEST_SOURCE'])
from app import archive, config, db
assert pathlib.Path(db.__file__).resolve().parent.parent == pathlib.Path(os.environ['STARWISH_TEST_SOURCE'])
assert config.SOUL_DIR == pathlib.Path(os.environ['STARWISH_SOUL_DIR']).resolve()
gate = config.SOUL_DIR.parent / 'go'
idx = int(sys.argv[1])
gate.with_name(f'ready-{idx}').touch()
timeout = time.monotonic() + 30
while not gate.exists():
    if time.monotonic() > timeout:
        raise TimeoutError('test start barrier')
    time.sleep(0.01)
"""
        processes = [subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", bootstrap + code, str(i)],
                                      cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for i in range(n)]
        try:
            deadline = time.monotonic() + 30
            while len(list(self.root.parent.glob("ready-*"))) != n:
                self.assertLess(time.monotonic(), deadline, "process start barrier")
                time.sleep(0.01)
            gate.touch()
            for worker in processes:
                _, err = worker.communicate(timeout=40)
                self.assertEqual(worker.returncode, 0, err.decode("utf8", "replace"))
        finally:
            for worker in processes:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=10)

    def test_parallel_processes_migrate_legacy_schema_preserving_vectors(self):
        with closing(sqlite3.connect(config.DB_PATH)) as conn:
            conn.executescript("CREATE TABLE stars(id INTEGER PRIMARY KEY, content TEXT NOT NULL, "
                               "created_at REAL NOT NULL, deleted_at REAL, hash TEXT);"
                               "CREATE TABLE embeddings(star_id INTEGER PRIMARY KEY, model TEXT, vec BLOB);"
                               "INSERT INTO stars VALUES(1,'legacy',10,NULL,'1');"
                               "INSERT INTO embeddings VALUES(1,'fixture',x'CAFE');")
        self.race("""db.init_db(force=True)
with db.get_conn() as conn:
    cols = {row['name'] for row in conn.execute('PRAGMA table_info(stars)')}
    assert {'uid', 'fused_into', 'generation', 'cat_major', 'cat_minor'} <= cols
    assert bytes(conn.execute('SELECT vec FROM embeddings').fetchone()[0]) == bytes.fromhex('cafe')
""")

    def test_parallel_archive_batches_stay_contiguous_and_raw_import_is_unique(self):
        self.race(r"""archive.append_messages([{'role': 'user', 'content': f'{idx};{i};'+'x'*4000} for i in range(9)],
                        session=f'fixture-{idx}', day='2026-12-05')
archive.append_raw_file('same.txt', 'raw fixture content\r\nnext line')
""")
        entries = [json.loads(line) for line in (config.ARCHIVE_DIR / "2026-12-05.jsonl").read_text("utf8").splitlines()]
        groups = [entries[i:i+9] for i in range(0, len(entries), 9)]
        self.assertEqual(len(groups), 6)
        for group in groups:
            self.assertEqual(len({item["session"] for item in group}), 1)
            self.assertEqual([int(item["content"].split(";")[1]) for item in group], list(range(9)))
        self.assertEqual((config.ARCHIVE_DIR / "imported/same.txt").read_text("utf8"), "raw fixture content\nnext line")


if __name__ == "__main__":
    unittest.main()
