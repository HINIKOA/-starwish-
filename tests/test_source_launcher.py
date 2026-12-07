"""Exercise the source launchers against an offline fake Python runtime."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FAKE_PYTHON = r"""#!/usr/bin/env bash
set -eu
if [ "$1" = "-c" ]; then
    if [[ "$2" == *sys.exit* ]]; then
        exit "${TEST_OLD_PYTHON:-0}"
    fi
    sha256sum "$3" | cut -d ' ' -f 1
elif [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
    mkdir -p "$3/bin"
    cp "$0" "$3/bin/python"
    chmod +x "$3/bin/python"
elif [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
    printf '%s\n' "$*" >> installs
    echo 'install stdout (must go to stderr)'
    sleep "${TEST_INSTALL_PAUSE:-0}"
    exit "${TEST_PIP_FAILURE:-0}"
else
    printf '%s\n' "$*"
fi
"""


def shell():
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    git_bash = Path(git).parents[1] / "bin" / "bash.exe" if git else None
    return str(git_bash) if git_bash is not None and git_bash.is_file() else None


@unittest.skipUnless(shell(), "Bash is required for the POSIX source launchers")
class SourceLauncherTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="starwish-source-launcher-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for filename in ("start.sh", "mcp.sh"):
            (self.root / filename).write_text((ROOT / filename).read_text(encoding="utf8"), encoding="utf8", newline="\n")
        self.lock = self.root / "requirements.lock"
        self.lock.write_text("package==1\n", encoding="ascii")
        self.installs = self.root / "installs"
        fake = self.root / "fake-python"
        fake.write_text(FAKE_PYTHON, encoding="ascii", newline="\n")
        fake.chmod(0o700)

    def launch(self, script="start.sh", *args, **extra_env):
        env = {**os.environ, "PYTHON": "./fake-python", **extra_env}
        return subprocess.run([shell(), script, *args], cwd=self.root, env=env, capture_output=True,
                              text=True, encoding="utf8", timeout=10)

    def test_start_and_mcp_use_same_hash_locked_environment(self):
        first = self.launch("start.sh", "--no-browser")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout.strip(), "run.py --no-browser")
        self.assertIn("install stdout", first.stderr)
        expected = "-m pip install --require-hashes --force-reinstall -r requirements.lock"
        self.assertEqual(self.installs.read_text("ascii").splitlines(), [expected])

        second = self.launch("mcp.sh")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout.strip(), "mcp_server.py")
        self.assertEqual(self.installs.read_text("ascii").splitlines(), [expected])

        self.lock.write_text("package==2\n", encoding="ascii")
        changed = self.launch("mcp.sh")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertEqual(changed.stdout.strip(), "mcp_server.py")
        self.assertEqual(self.installs.read_text("ascii").splitlines(), [expected, expected])

    def test_missing_lock_fails_without_falling_back(self):
        self.lock.unlink()
        result = self.launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requirements.lock", result.stderr)
        self.assertFalse(self.installs.exists())

    def test_unsupported_interpreter_does_not_install(self):
        result = self.launch(TEST_OLD_PYTHON="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Python 3.11", result.stderr)
        self.assertFalse(self.installs.exists())

    def test_install_failure_does_not_record_stamp_or_run(self):
        failed = self.launch(TEST_PIP_FAILURE="1")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, "")
        self.assertFalse((self.root / ".venv" / ".starwish-requirements-sha256").exists())
        self.assertEqual(self.launch().returncode, 0)
        self.assertEqual(len(self.installs.read_text("ascii").splitlines()), 2)

    def test_parallel_launchers_do_not_install_simultaneously(self):
        env = {**os.environ, "PYTHON": "./fake-python", "TEST_INSTALL_PAUSE": "1"}
        options = dict(cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf8")
        with subprocess.Popen([shell(), "start.sh"], **options) as web, subprocess.Popen(
            [shell(), "mcp.sh"], **options
        ) as mcp:
            for process, expected in ((web, "run.py"), (mcp, "mcp_server.py")):
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertEqual(stdout.strip(), expected)
        self.assertEqual(len(self.installs.read_text("ascii").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
