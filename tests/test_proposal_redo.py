"""Subprocess kill points for SQLite-backed proposal redo."""
import os
import subprocess
import sys
import tempfile
import unittest


CRASH = r"""
import os
from app.core import proposals

p = proposals.create_proposal("identity", "redo test", mode="append")
point = os.environ["CRASH_POINT"]
targets = {
    "before_commit": ("_persist_intent", True),
    "before_core": ("write_core", False),
    "after_core": ("write_core", True),
    "after_first_audit": ("append_unique_event", True),
    "before_finalize_commit": ("_complete_decision", True),
}
target, call_first = targets[point]
original = getattr(proposals, target)
def crash(*args, **kwargs):
    if target in ('_persist_intent', '_complete_decision'):
        assert args[0].execute('PRAGMA synchronous').fetchone()[0] == 2
    if call_first:
        original(*args, **kwargs)
    os._exit(71)
setattr(proposals, target, crash)
proposals.decide_proposal(p["id"], True, True)
"""

VERIFY_APPROVED = r"""
from app import config, db
from app import core

assert len(core.list_history(with_diff=False)) == 1
assert core.load_core()["sections"]["identity"]["content"] == "redo test"
assert 'redo test' in config.CORE_MD.read_text('utf-8')
assert core.get_proposal(1)["status"] == "approved"
try:
    core.decide_proposal(1, False, True)
except ValueError:
    pass
else:
    raise AssertionError("committed approval was reversed")
events = db.read_events()
assert sum(e["type"] == "core_change" and e.get("source") == "proposal" for e in events) == 1
assert sum(e["type"] == "proposal_approve" for e in events) == 1
assert core.undo_last()["applied"]
assert core.load_core()["sections"]["identity"]["content"] == ""
assert core.get_proposal(1)["status"] == "approved"
"""


class ProposalCrashRedoTest(unittest.TestCase):
    def child(self, soul, script, *, point="", expected=0):
        env = {**os.environ, "STARWISH_SOUL_DIR": soul, "CRASH_POINT": point}
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script], env=env,
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, expected, result.stderr)

    def test_commit_then_crash_completes_exactly_once(self):
        for point in ("before_core", "after_core", "after_first_audit", "before_finalize_commit"):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as soul:
                self.child(soul, CRASH, point=point, expected=71)
                self.child(soul, VERIFY_APPROVED)

    def test_exit_before_intent_commit_does_not_authorize_approval(self):
        with tempfile.TemporaryDirectory() as soul:
            self.child(soul, CRASH, point="before_commit", expected=71)
            self.child(soul, r"""
from app import core
assert core.get_proposal(1)["status"] == "pending"
assert core.load_core()["sections"]["identity"]["content"] == ""
assert core.decide_proposal(1, False, True)["status"] == "rejected"
assert not core.list_history()
""")

    def test_torn_audit_tail_preserves_valid_history(self):
        with tempfile.TemporaryDirectory() as soul:
            self.child(soul, CRASH, point="after_first_audit", expected=71)
            self.child(soul, r"""
from app import config
with config.EVENTS_PATH.open("ab") as stream:
    stream.write(b'{"type":"core_change","bad":"\xff')
""")
            self.child(soul, VERIFY_APPROVED)

    def test_crash_after_core_json_repairs_mirror(self):
        with tempfile.TemporaryDirectory() as soul:
            self.child(soul, r"""
import os
from app import config, core
core.load_core()
p = core.create_proposal('identity', 'redo test', mode='append')
write = config._atomic_write_text
def crash(path, text):
    if path == config.CORE_MD:
        os._exit(71)
    write(path, text)
config._atomic_write_text = crash
core.decide_proposal(p['id'], True, True)
""", expected=71)
            self.child(soul, VERIFY_APPROVED)

    def test_conflicting_sqlite_decision_leaves_core_and_history_untouched(self):
        with tempfile.TemporaryDirectory() as soul:
            self.child(soul, CRASH, point="before_core", expected=71)
            self.child(soul, r"""
from app import config, core, db
with db.get_conn() as conn:
    conn.execute("UPDATE proposals SET status='rejected' WHERE id=1")
original = config.CORE_JSON.read_bytes()
try:
    core.load_core()
except core.CoreCorruptError:
    pass
else:
    raise AssertionError("conflicting decision was replayed")
assert config.CORE_JSON.read_bytes() == original
assert not any(e["type"] == "proposal_approve" for e in db.read_events())
""")
