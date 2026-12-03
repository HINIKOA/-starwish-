import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import config
from app.server import app


ORIGIN = "http://127.0.0.1:17863"
URL = "/api/providers/fixture/reveal-key"
KEY = "synthetic-provider-key-fixture-8431"


class ProviderKeyRevealTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        paths = patch.multiple(config, SOUL_DIR=root, CONFIG_PATH=root / "config.json", _master_passphrase=None)
        paths.start()
        self.addCleanup(paths.stop)
        self.client = TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)
        config.update_config({"providers": [{"id": "fixture", "api_key": KEY}]})

    def test_same_origin_reveal_is_explicit_non_cached_and_read_only(self):
        before = config.CONFIG_PATH.read_bytes()
        self.assertNotIn(KEY, self.client.get("/api/settings").text)
        self.assertEqual(self.client.get(URL).status_code, 405)
        response = self.client.post(URL, headers={"Origin": ORIGIN})
        self.assertEqual(response.json(), {"api_key": KEY})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(config.CONFIG_PATH.read_bytes(), before)
        self.assertEqual(self.client.post("/api/providers/other/reveal-key", headers={"Origin": ORIGIN}).status_code, 404)

    def test_rejects_nonlocal_missing_and_cross_origin_requests(self):
        for headers in ({}, {"Origin": "http://localhost:17863"},
                        {"Origin": ORIGIN, "Sec-Fetch-Site": "same-site"},
                        {"Origin": ORIGIN, "Host": "remote.invalid"}):
            response = self.client.post(URL, headers=headers)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn(KEY, response.text)
        with TestClient(app, base_url=ORIGIN, client=("192.0.2.6", 50000)) as remote:
            self.assertEqual(remote.post(URL, headers={"Origin": ORIGIN}).status_code, 403)

    def test_requires_owner_and_does_not_reveal_locked_secrets(self):
        config.update_config({"core": {"owner_token": "fixture-owner-token"}})
        self.assertEqual(self.client.post(URL, headers={"Origin": ORIGIN}).status_code, 403)
        owner = {"Origin": ORIGIN, "X-StarWish-Owner": "fixture-owner-token"}
        self.assertEqual(self.client.post(URL, headers=owner).json(), {"api_key": KEY})
        config.enable_secret_encryption("fixture-encryption-passphrase")
        config.set_master_passphrase(None)
        locked = self.client.post(URL, headers=owner)
        self.assertEqual(locked.status_code, 423)
        self.assertNotIn(KEY, locked.text)
        config.set_master_passphrase("fixture-encryption-passphrase")
        self.assertEqual(self.client.post(URL, headers=owner).json(), {"api_key": KEY})
