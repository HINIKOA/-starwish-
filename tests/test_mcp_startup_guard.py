import asyncio
import io
import unittest
from contextlib import asynccontextmanager, redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

import mcp_server


class McpStartupGuardTest(unittest.TestCase):
    def test_sdk_preflight_failure_permits_fallback(self):
        with patch.object(mcp_server, "_prepare_sdk", side_effect=ValueError("schema unavailable")):
            with redirect_stderr(io.StringIO()) as errors:
                self.assertFalse(mcp_server.run_sdk(object()))
        self.assertIn("内置 stdio", errors.getvalue())

    def test_event_loop_initialization_failure_permits_fallback(self):
        def fail_early(_serve):
            raise RuntimeError("event loop failed")

        prepared = (object(), object(), SimpleNamespace(run=fail_early), None, object, object, object, object)
        with patch.object(mcp_server, "_prepare_sdk", return_value=prepared), redirect_stderr(io.StringIO()):
            self.assertFalse(mcp_server.run_sdk(object()))

    def test_after_stdio_ownership_process_exits_without_fallback(self):
        @asynccontextmanager
        async def stdio():
            yield object(), object()

        async def run(*args):
            raise RuntimeError("already on the wire")

        prepared = (SimpleNamespace(run=run), object(), SimpleNamespace(run=lambda serve: asyncio.run(serve())),
                    stdio, object, object, object, object)
        with patch.object(mcp_server, "_prepare_sdk", return_value=prepared), redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as exc:
                mcp_server.run_sdk(object())
        self.assertEqual(exc.exception.code, 1)
        self.assertNotIn("内置 stdio", errors.getvalue())
