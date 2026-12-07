import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import mcp_server
from app import config, core, db, providers
from app.mcp_contract import ToolInputError
from app.server import app


class RequestBoundariesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="starwish-boundaries-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        root = self.root / "soul"
        patched = patch.multiple(config, SOUL_DIR=root, DB_PATH=root/"soul.db",
                                 CONFIG_PATH=root/"config.json", EVENTS_PATH=root/"events.jsonl",
                                 CORE_JSON=root/"core.json", CORE_MD=root/"core.md", STATE_PATH=root/"state.json",
                                 ARCHIVE_DIR=root/"archive", SNAPSHOT_DIR=root/"snapshots")
        patched.start()
        self.addCleanup(patched.stop)
        config.update_config({"memory": {"semantic": False}, "embed": {"auto_download": False}})
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_origin_gate_on_read_and_owner_gate_on_write(self):
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get("/api/health", headers={"Origin": "https://other.invalid"}).status_code, 403)
        self.assertEqual(self.client.get("/api/health", headers={"Host": "other.invalid"}).status_code, 403)
        config.update_config({"core": {"owner_token": "owner-fixture"}})
        body = {"section": "identity", "content": "fixture identity", "confirm": True}
        denied = self.client.put("/api/core", json=body)
        self.assertEqual((denied.status_code, denied.json()["code"]), (403, "owner_required"))
        for route in ("/api/import/path", "/api/sync/restore", "/api/secrets/decrypt",
                      "/api/providers/models", "/api/providers/check", "/api/proposals/1/approve"):
            self.assertEqual(self.client.post(route, json={}).status_code, 403, route)
        self.assertEqual(core.load_core()["rev"], 0)
        allowed = self.client.put("/api/core", headers={"x-starwish-owner": "owner-fixture"}, json=body)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(core.load_core()["rev"], 1)

    def test_remote_owner_sync_explicit_auth(self):
        config.update_config({"core": {"owner_token": "owner-fixture"}})
        with TestClient(app, base_url="https://backup.invalid", client=("192.0.2.8", 9000)) as remote:
            self.assertEqual(remote.get("/api/sync/delta").status_code, 403)
            got = remote.get("/api/sync/delta", headers={"Authorization": "Bearer owner-fixture"})
            self.assertEqual(got.status_code, 200)
            self.assertEqual(got.json()["format"], "starwish-delta-1")

    def test_proxy_without_key_never_resolves_or_injects(self):
        with patch("app.proxy._upstream") as upstream, patch("app.proxy.inject") as inject:
            self.assertEqual(self.client.post("/v1/chat/completions", json={"messages": []}).status_code, 401)
            self.assertEqual(self.client.get("/v1/models").status_code, 401)
            config.update_config({"proxy": {"proxy_key": "proxy-fixture"}})
            self.assertEqual(self.client.post("/v1/chat/completions", json={"messages": []}).status_code, 401)
        upstream.assert_not_called()
        inject.assert_not_called()

    def test_path_import_requires_explicit_root_and_valid_unicode(self):
        allowed = self.root/"allowed"
        allowed.mkdir()
        note = allowed/"note.txt"
        note.write_text("A synthetic import fixture.", encoding="utf8")
        outside = self.root/"outside.txt"
        outside.write_text("A disallowed fixture.", encoding="utf8")
        post = lambda path: self.client.post("/api/import/path", json={"path": str(path)})
        self.assertEqual(post(note).status_code, 403)
        self.assertEqual(self.client.put("/api/settings", json={"imports": {"allowed_roots": [str(allowed)]}}).status_code, 200)
        self.assertEqual(post(outside).status_code, 403)
        self.assertEqual(post(note).status_code, 200)
        with db.get_conn() as c:
            before = c.execute("SELECT COUNT(*) FROM stars").fetchone()[0]
        bad = self.client.post("/api/stars", content=b'{"content":"\\ud800"}',
                               headers={"Content-Type": "application/json"})
        self.assertEqual(bad.status_code, 400)
        with db.get_conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM stars").fetchone()[0], before)

    def test_service_check_never_retains_secret_for_different_destination(self):
        config.update_config({"llm": {"base_url": "https://provider.invalid/v1", "api_key": "fixture-key",
                                       "protocol": "openai"}})
        with patch.object(providers,"list_models",return_value={"models": []}) as upstream:
            denied = self.client.post("/api/providers/models",
                                      json={"id":"legacy","base_url":"https://different.invalid/v1"})
            self.assertEqual(denied.status_code, 400)
            upstream.assert_not_called()
            self.assertEqual(self.client.post("/api/providers/models", json={"id":"legacy"}).status_code, 200)
            upstream.assert_called_once_with("https://provider.invalid/v1","fixture-key","openai")

    def test_mcp_opt_in_needs_real_owner_credential(self):
        config.update_config({"core":{"owner_token":"owner-fixture", "mcp_owner_edit":True}})
        args = dict(section="preferences", content="fixture edit", owner_instruction="fixture authorization")
        mcp_server.TOOL_CONTRACT.call("update_core", args)
        self.assertEqual(core.load_core()["rev"], 0)
        self.assertEqual(len(core.list_proposals("pending")), 1)
        mcp_server.TOOL_CONTRACT.call("update_core", {**args, "owner_token":"owner-fixture"})
        self.assertEqual(core.load_core()["rev"], 1)
        with self.assertRaises(ToolInputError):
            mcp_server.TOOL_CONTRACT.call("remember", {"content":"fixture", "importance":0})
        with self.assertRaises(ToolInputError):
            mcp_server.TOOL_CONTRACT.call("recall", {"query":"fixture", "budget_tokens":16001})
        with self.assertRaises(ToolInputError):
            mcp_server.TOOL_CONTRACT.call("remember", {"content":"fixture", "extra":"fixture"})
        with db.get_conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM stars").fetchone()[0], 0)
