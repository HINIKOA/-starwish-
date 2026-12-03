"""Crash recovery is tested in isolated soul directories and fresh processes."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import httpx

from tests.smoke_test import free_port, wait_up


class SnapshotCrashRecoveryTest(unittest.TestCase):
    def test_live_web_and_mcp_wait_during_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = dict(os.environ, STARWISH_SOUL_DIR=str(root / "soul"), PYTHONIOENCODING="utf-8",
                       STARWISH_NO_EMBED_BOOT="1", STARWISH_NO_DAILY="1", STARWISH_NO_WATCH="1",
                       STARWISH_NO_SCHEDULER="1", STARWISH_MCP_FALLBACK="1")
            port = free_port()
            base = f"http://127.0.0.1:{port}"
            paused, release = root / "paused", root / "release"
            launcher = r'''
import sys, time
from app import config, sync
from run import main
replace = sync.durable_replace
def pause(src, dst):
    replace(src, dst)
    if dst == config.DB_PATH:
        config.SOUL_DIR.with_name('paused').touch()
        deadline = time.monotonic() + 15
        while not config.SOUL_DIR.with_name('release').exists():
            if time.monotonic() > deadline:
                raise TimeoutError('restore test did not release')
            time.sleep(0.02)
sync.durable_replace = pause
main()
'''
            with subprocess.Popen(
                [sys.executable, "-c", launcher, "--no-browser", "--port", str(port)], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
            ) as web, subprocess.Popen(
                [sys.executable, "mcp_server.py"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                encoding="utf-8",
            ) as mcp, ThreadPoolExecutor(max_workers=4) as tasks:
                def api(method, path, **kw):
                    reply = httpx.request(method, base + path, timeout=25, trust_env=False, **kw)
                    return reply.raise_for_status().json()

                def rpc(seq, method, params):
                    mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq, "method": method, "params": params}) + "\n")
                    mcp.stdin.flush()
                    for line in mcp.stdout:
                        reply = json.loads(line)
                        if reply.get("id") == seq:
                            return reply["result"]
                    raise AssertionError("MCP exited before replying")

                try:
                    self.assertTrue(wait_up(base + "/api/health", timeout=25))
                    api("PUT", "/api/core", json={"section": "identity", "content": "backup identity", "confirm": True})
                    api("POST", "/api/stars", json={"content": "backupstar orchard", "summary": "backupstar orchard"})
                    name = api("POST", "/api/sync/snapshot")["name"]
                    api("PUT", "/api/core", json={"section": "identity", "content": "current identity", "confirm": True})
                    api("POST", "/api/stars", json={"content": "currentstar orchard", "summary": "currentstar orchard"})
                    tasks.submit(rpc, 1, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                 "clientInfo": {"name": "snapshot-test", "version": "1"}}).result(timeout=10)
                    recall = {"name": "recall", "arguments": {"query": "orchard", "budget_tokens": 600}}
                    self.assertIn("currentstar", str(tasks.submit(rpc, 2, "tools/call", recall).result(timeout=10)))
                    restore = tasks.submit(api, "POST", "/api/data/restore", json={"name": name, "confirm": True})
                    deadline = time.monotonic() + 8
                    while not paused.exists() and not restore.done() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(paused.exists())
                    web_read = tasks.submit(api, "GET", "/api/core")
                    mcp_read = tasks.submit(rpc, 3, "tools/call", recall)
                    web_write = tasks.submit(api, "POST", "/api/stars", json={"content": "queued during restore"})
                    time.sleep(0.4)
                    self.assertFalse(web_read.done())
                    self.assertFalse(mcp_read.done())
                    self.assertFalse(web_write.done())
                    release.touch()
                    self.assertTrue(restore.result(timeout=15)["ok"])
                    self.assertEqual(web_read.result(timeout=10)["sections"]["identity"]["content"], "backup identity")
                    recovered = str(mcp_read.result(timeout=10))
                    self.assertIn("backupstar", recovered)
                    self.assertNotIn("currentstar", recovered)
                    created = web_write.result(timeout=10)
                    self.assertIn(created["id"], [star["id"] for star in api("GET", "/api/stars")])
                finally:
                    release.touch()
                    for proc in (mcp, web):
                        if proc.poll() is None:
                            proc.terminate()

    def test_shared_composite_view_does_not_mix_generations(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            setup = r'''
import json
from app import config
from app.db import get_conn
from app.sync import build_zip_bytes
with get_conn() as c:
    c.execute("CREATE TABLE generation (value TEXT)")
    c.execute("INSERT INTO generation VALUES ('new')")
config.CORE_JSON.write_text(json.dumps({'sections': {'identity': {'content': 'new'}}}))
(config.SOUL_DIR / 'input.zip').write_bytes(build_zip_bytes())
with get_conn() as c:
    c.execute("UPDATE generation SET value='old'")
config.CORE_JSON.write_text(json.dumps({'sections': {'identity': {'content': 'old'}}}))
'''
            self.assertEqual(subprocess.run([sys.executable, "-c", setup], env=env, timeout=30).returncode, 0)
            reader = r'''
import json
from app import config
from app.db import get_conn
from app.snapshot_guard import soul_guard
with soul_guard():
    core = json.loads(config.CORE_JSON.read_text())['sections']['identity']['content']
    print('ready', flush=True)
    input()
    with get_conn() as c:
        db = c.execute('SELECT value FROM generation').fetchone()[0]
    assert core == db == 'old', (core, db)
'''
            holder = subprocess.Popen([sys.executable, "-u", "-c", reader], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                restore = "from app.sync import restore_bytes\nfrom app import config\nprint('trying',flush=True)\nrestore_bytes((config.SOUL_DIR / 'input.zip').read_bytes())"
                worker = subprocess.Popen([sys.executable, "-u", "-c", restore], env=env, stdout=subprocess.PIPE, text=True)
                self.assertEqual(worker.stdout.readline().strip(), "trying")
                time.sleep(0.5)
                self.assertIsNone(worker.poll())
                holder.stdin.write("\n")
                holder.stdin.flush()
                self.assertEqual(holder.wait(timeout=10), 0)
                self.assertEqual(worker.wait(timeout=30), 0)
                worker.stdout.close()
            finally:
                if holder.poll() is None:
                    holder.terminate()
                holder.wait(timeout=10)
                holder.stdin.close()
                holder.stdout.close()

    def test_snapshot_waits_for_proposal_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            writer = r'''
from app.core import create_proposal
from app.db import log_event
def pause(kind, **record):
    print('proposal committed', flush=True)
    input()
    log_event(kind, **record)
create_proposal('identity', 'fixture', emit=pause)
'''
            snapshot = r'''
import io, zipfile
from app.sync import build_zip_bytes
print('trying', flush=True)
with zipfile.ZipFile(io.BytesIO(build_zip_bytes())) as archive:
    assert b'proposal_create' in archive.read('events.jsonl')
'''
            with subprocess.Popen([sys.executable, "-u", "-c", writer], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True) as writing:
                try:
                    self.assertEqual(writing.stdout.readline().strip(), "proposal committed")
                    with subprocess.Popen([sys.executable, "-u", "-c", snapshot], env=env,
                                          stdout=subprocess.PIPE, text=True) as backup:
                        try:
                            self.assertEqual(backup.stdout.readline().strip(), "trying")
                            time.sleep(0.4)
                            self.assertIsNone(backup.poll())
                            writing.stdin.write("\n")
                            writing.stdin.flush()
                            self.assertEqual(writing.wait(timeout=10), 0)
                            self.assertEqual(backup.wait(timeout=10), 0)
                        finally:
                            if backup.poll() is None:
                                backup.terminate()
                finally:
                    if writing.poll() is None:
                        writing.terminate()

    def test_restore_waits_for_active_database_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            setup = "from app.db import init_db\nfrom app.sync import build_zip_bytes\nfrom app import config\ninit_db()\n(config.SOUL_DIR / 'input.zip').write_bytes(build_zip_bytes())"
            self.assertEqual(subprocess.run([sys.executable, "-c", setup], env=env, timeout=30).returncode, 0)
            hold = "from app.db import get_conn\nwith get_conn() as c:\n c.execute('SELECT * FROM stars').fetchall()\n print('ready',flush=True)\n input()"
            holder = subprocess.Popen([sys.executable, "-u", "-c", hold], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                restore = "from app.sync import restore_bytes\nfrom app import config\nprint('trying',flush=True)\nrestore_bytes((config.SOUL_DIR / 'input.zip').read_bytes())"
                worker = subprocess.Popen([sys.executable, "-u", "-c", restore], env=env, stdout=subprocess.PIPE, text=True)
                self.assertEqual(worker.stdout.readline().strip(), "trying")
                time.sleep(0.5)
                self.assertIsNone(worker.poll())
                holder.stdin.write("\n")
                holder.stdin.flush()
                self.assertEqual(worker.wait(timeout=30), 0)
                worker.stdout.close()
            finally:
                holder.terminate()
                holder.wait(timeout=10)
                holder.stdin.close()
                holder.stdout.close()

    def test_hard_exit_after_commit_keeps_new_files(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            script = r'''
import io, os, zipfile
from app import sync, config
from app.db import init_db
init_db()
(config.SOUL_DIR / "extra.txt").write_text("before")
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("core.json", "{}")
    z.writestr("extra.txt", "after")
original = sync.durable_replace
def crash(src, dst):
    original(src, dst)
    if dst.name == "committed":
        os._exit(78)
sync.durable_replace = crash
sync.restore_bytes(buf.getvalue())
'''
            result = subprocess.run([sys.executable, "-c", script], env=env, timeout=60)
            self.assertEqual(result.returncode, 78)
            recovery = subprocess.run([sys.executable, "-c", "from app.snapshot_guard import soul_guard\nwith soul_guard(): pass"], env=env, timeout=60)
            self.assertEqual(recovery.returncode, 0)
            self.assertEqual((Path(directory) / "extra.txt").read_text(), "after")

    def test_unsafe_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            script = r'''
import io, zipfile
from app.sync import restore_bytes
for name in ("../escape", "config.lock", "CON.txt", "a/../b", ".starwish-restore/x", "SOUL.DB"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("core.json", "{}")
        z.writestr(name, "bad")
    try:
        restore_bytes(buf.getvalue())
    except ValueError:
        continue
    raise AssertionError(name)
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("core.json", "not json")
try:
    restore_bytes(buf.getvalue())
except ValueError:
    pass
else:
    raise AssertionError("invalid core")
'''
            result = subprocess.run([sys.executable, "-c", script], env=env, timeout=60)
            self.assertEqual(result.returncode, 0)

    def test_shared_and_exclusive_process_competition(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            holder = subprocess.Popen([sys.executable, "-u", "-c", "from app.snapshot_guard import soul_guard\nwith soul_guard():\n print('ready', flush=True)\n input()"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                shared = subprocess.run([sys.executable, "-c", "from app.snapshot_guard import soul_guard\nwith soul_guard(): pass"], env=env, timeout=10)
                self.assertEqual(shared.returncode, 0)
                exclusive = subprocess.Popen([sys.executable, "-u", "-c", "from app.snapshot_guard import soul_guard\nprint('trying',flush=True)\nwith soul_guard(exclusive=True): pass"], env=env, stdout=subprocess.PIPE, text=True)
                self.assertEqual(exclusive.stdout.readline().strip(), "trying")
                time.sleep(0.5)
                self.assertIsNone(exclusive.poll())
                holder.stdin.write("\n")
                holder.stdin.flush()
                self.assertEqual(exclusive.wait(timeout=10), 0)
                exclusive.stdout.close()
            finally:
                holder.terminate()
                holder.wait(timeout=10)
                holder.stdin.close()
                holder.stdout.close()

    def test_hard_exit_during_replace_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            script = r'''
import os
from app import sync, config
from app.core import load_core
from app.core.store import write_core
from app.db import get_conn, log_event
with get_conn() as conn:
    conn.execute("CREATE TABLE generation (value TEXT)")
    conn.execute("INSERT INTO generation VALUES ('after')")
core = load_core()
core['sections']['identity']['content'] = 'after'
write_core(core)
(config.SOUL_DIR / 'extra.txt').write_text('after')
snapshot = sync.build_zip_bytes()
with get_conn() as conn:
    conn.execute("UPDATE generation SET value='before'")
core['sections']['identity']['content'] = 'before'
write_core(core)
(config.SOUL_DIR / 'extra.txt').write_text('before')
config.update_state(marker='before')
log_event('before_crash')
original = sync.durable_replace
def crash(src, dst):
    original(src, dst)
    if dst.name == "extra.txt":
        os._exit(77)
sync.durable_replace = crash
sync.restore_bytes(snapshot)
'''
            result = subprocess.run([sys.executable, "-c", script], env=env, timeout=60)
            self.assertEqual(result.returncode, 77)
            recovery = subprocess.run([sys.executable, "-c", r'''
from app import config
from app.core import load_core
from app.db import get_conn, read_events
assert load_core()['sections']['identity']['content'] == 'before'
with get_conn() as conn:
    assert conn.execute('SELECT value FROM generation').fetchone()[0] == 'before'
assert config.load_state()['marker'] == 'before'
assert [event['type'] for event in read_events()] == ['before_crash']
'''], env=env, timeout=60)
            self.assertEqual(recovery.returncode, 0)
            self.assertEqual((Path(directory) / "extra.txt").read_text(), "before")
            self.assertFalse((Path(directory) / ".starwish-restore").exists())

    def test_older_backup_recreates_optional_tables_in_same_process(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            result = subprocess.run([sys.executable, "-c", r'''
from app import jobs, sync
from app.db import init_db
from app.watch import store
init_db()
backup = sync.build_zip_bytes()
jobs.start('watch', 'fixture')
store.upsert_fragment('test', 'session', 'task', 'fixture', '', 'open')
assert len(jobs.list_jobs()) == 1 and len(store.list_tasks()) == 1
assert sync.restore_bytes(backup)['ok']
assert jobs.list_jobs() == [] and store.list_tasks() == []
jobs.start('watch', 'after')
store.upsert_fragment('test', 'session', 'task', 'after', '', 'open')
assert jobs.list_jobs()[0]['title'] == 'after'
assert store.list_tasks()[0]['last_fragment'] == 'after'
'''], env=env, timeout=60)
            self.assertEqual(result.returncode, 0)

    def test_old_archive_does_not_restore_machine_local_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, STARWISH_SOUL_DIR=directory)
            result = subprocess.run([sys.executable, "-c", r'''
import io, zipfile
from app import config, sync
from app.db import init_db
init_db()
local = ('graphflow-workspaces.sqlite3', 'codex-compact.sqlite3', 'mcp-connections/fixture.json')
for name in local:
    path = config.SOUL_DIR / name
    path.parent.mkdir(exist_ok=True)
    path.write_text('keep')
with zipfile.ZipFile(io.BytesIO(sync.build_zip_bytes())) as built:
    assert not set(local).intersection(built.namelist())
old = io.BytesIO()
with zipfile.ZipFile(old, 'w') as archive:
    archive.writestr('core.json', '{}')
    for name in local:
        archive.writestr(name, 'old')
assert sync.restore_bytes(old.getvalue())['ok']
assert all((config.SOUL_DIR / name).read_text() == 'keep' for name in local)
'''], env=env, timeout=60)
            self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
