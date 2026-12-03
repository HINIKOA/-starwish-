import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import httpx

from app import config, core, db, fusion, stars
from app.voice import models


class IntegrityRepairsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = root = Path(folder.name)
        paths = patch.multiple(
            config, SOUL_DIR=root, CONFIG_PATH=root / "config.json", DB_PATH=root / "soul.db",
            STATE_PATH=root / "state.json", EVENTS_PATH=root / "events.jsonl",
            ARCHIVE_DIR=root / "archive", SNAPSHOT_DIR=root / "snapshots",
            CORE_JSON=root / "core.json", CORE_MD=root / "core.md")
        paths.start()
        self.addCleanup(paths.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("STARWISH_WATCH_CODEX_ONLY_SESSION", None)
        os.environ.pop("STARWISH_VOICE_MODEL_BASE", None)
        for feature in ("WATCH", "DAILY", "EMBED_BOOT", "SCHEDULER"):
            os.environ[f"STARWISH_NO_{feature}"] = "1"

    def test_config_concurrent_updates_survive_and_corruption_is_preserved(self):
        ready = Barrier(2)

        def save(patch):
            ready.wait(timeout=5)
            config.update_config(patch)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(save, ({"llm": {"model": "one"}}, {"proxy": {"budget_tokens": 77}})))
        result = config.load_raw_config()
        self.assertEqual(result["llm"]["model"], "one")
        self.assertEqual(result["proxy"]["budget_tokens"], 77)
        bad = b'{"broken":'
        config.CONFIG_PATH.write_bytes(bad)
        with self.assertRaises(ValueError):
            config.update_config({"proxy": {"budget_tokens": 88}})
        self.assertEqual(config.CONFIG_PATH.read_bytes(), bad)

    def test_core_cross_process_edits_preserve_both_sections(self):
        script = """
import sys
import time
from pathlib import Path
from app import core
from app.core import edit

root, section = Path(sys.argv[1]), sys.argv[2]
ready, other = root / section, root / ('owner' if section == 'identity' else 'identity')
ready.touch()
deadline = time.monotonic() + 6
while not other.exists():
    if time.monotonic() > deadline:
        raise TimeoutError('fixture barrier')
    time.sleep(.01)

original = edit.load_core
def slow_read():
    result = original()
    time.sleep(.12)
    return result
edit.load_core = slow_read
core.set_section(section, section + '-content', confirm=True)
"""
        env = {**os.environ, "STARWISH_SOUL_DIR": str(self.root)}

        def edit_section(section):
            return subprocess.run([sys.executable, "-B", "-c", script, str(self.root), section],
                                  env=env, timeout=12, capture_output=True, text=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            for result in pool.map(edit_section, ("identity", "owner")):
                self.assertEqual(result.returncode, 0, result.stderr)
        actual = core.load_core()
        self.assertEqual(actual["rev"], 2)
        self.assertEqual(actual["sections"]["identity"]["content"], "identity-content")
        self.assertEqual(actual["sections"]["owner"]["content"], "owner-content")

    def test_corrupt_core_is_not_replaced(self):
        original = b'{"bad"'
        config.CORE_JSON.write_bytes(original)
        with self.assertRaises(core.CoreCorruptError):
            core.set_section("owner", "new value", confirm=True)
        self.assertEqual(config.CORE_JSON.read_bytes(), original)

    def test_corrupt_core_does_not_prevent_web_startup(self):
        from fastapi.testclient import TestClient
        from app.server import app

        original = b'{"bad"'
        config.CORE_JSON.write_bytes(original)
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/health").status_code, 200)
            self.assertEqual(client.get("/api/core").status_code, 400)
        self.assertEqual(config.CORE_JSON.read_bytes(), original)

    def test_concurrent_proposal_decisions_have_one_winner(self):
        proposal = core.create_proposal("owner", "a named fixture")
        ready = Barrier(2)

        def decide(approve):
            ready.wait(timeout=5)
            try:
                return core.decide_proposal(proposal["id"], approve, confirm=True)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [item for item in pool.map(decide, (True, False)) if item is not None]
        self.assertEqual(len(results), 1)
        status = core.get_proposal(proposal["id"])["status"]
        self.assertEqual(status, results[0]["status"])
        self.assertEqual(core.load_core()["sections"]["owner"]["content"],
                         "a named fixture" if status == "approved" else "")

    def test_fusion_rejects_a_changed_member(self):
        a = stars.add_star("Tea was served after dinner.", classify=False)["id"]
        b = stars.add_star("Tea was served before dinner.", classify=False)["id"]

        def chat(_messages):
            stars.update_star(a, content="Coffee was served after dinner.")
            return '{"content":"Tea was served at dinner.","summary":"Tea"}'

        with self.assertRaisesRegex(ValueError, "已变化"):
            fusion.fuse([a, b], chat=chat)
        self.assertEqual(stars.get_star(a)["content"], "Coffee was served after dinner.")
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stars WHERE fused_into IS NULL").fetchone()[0], 2)

    def test_voice_head_probes_never_request_a_get_body(self):
        called = []

        def respond(request):
            called.append(request.method)
            return httpx.Response(200 if request.url.host == "ok.invalid" else 405)

        original = httpx.Client
        with patch.object(models.httpx, "Client", side_effect=lambda **kw: original(
                transport=httpx.MockTransport(respond), **kw)):
            result = models.probe_sources(["https://no.invalid/a", "https://ok.invalid/a"])
        self.assertEqual(called, ["HEAD", "HEAD"])
        self.assertEqual(result[0][0], "https://ok.invalid/a")
        self.assertIsNone(result[1][1])

    def test_voice_default_sources_and_explicit_override(self):
        for kind in models.MODELS:
            with self.subTest(kind=kind):
                hosts = {httpx.URL(url).host for url in models._candidate_urls(kind, {})}
                self.assertEqual(hosts, {"github.com", "huggingface.co", "hf-mirror.com"})
                explicit = models._candidate_urls(kind, {"model_base_url": "https://local.invalid/models"})
                self.assertEqual(len(explicit), 1)
                self.assertEqual(httpx.URL(explicit[0]).host, "local.invalid")

    def test_segmentation_accepts_the_same_hash_from_raw_or_tar(self):
        data = b"segmentation fixture"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:bz2") as archive:
            member = tarfile.TarInfo("fixtures/model.int8.onnx")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        meta = {"size": len(buf.getvalue()), "member": "model.int8.onnx", "sha256": hashlib.sha256(data).hexdigest()}
        for payload in (data, buf.getvalue(), b"not the model"):
            with self.subTest(size=len(payload)), httpx.Client(transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, content=payload))) as client, patch.object(
                        models.httpx, "stream", side_effect=lambda method, url, **_: client.stream(method, url)):
                url = "https://model.invalid/fixture"
                if payload == b"not the model":
                    with self.assertRaisesRegex(ValueError, "SHA-256"):
                        models._verified_payload(url, meta, "fixture")
                else:
                    self.assertEqual(models._verified_payload(url, meta, "fixture"), data)

    def test_voice_retries_hash_mismatch_without_replacing_existing_file(self):
        data = b"small verified fixture"
        target = self.root / "voice.onnx"
        target.write_bytes(b"previous")
        urls = ["https://bad.invalid/a", "https://ok.invalid/a"]
        fetched = []

        def respond(request):
            fetched.append(request.url.host)
            self.assertEqual(target.read_bytes(), b"previous")
            return httpx.Response(200, content=b"corrupt" if len(fetched) == 1 else data)

        client = httpx.Client(transport=httpx.MockTransport(respond))
        self.addCleanup(client.close)
        meta = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        with patch.dict(models.MODELS, {"embedding": meta}), patch.object(models, "model_path", return_value=target), \
                patch.object(models, "_candidate_urls", return_value=urls), \
                patch.object(models, "_probe", side_effect=lambda url: 0.01 if url == urls[0] else 0.02), \
                patch.object(models.httpx, "stream", side_effect=lambda method, url, **_: client.stream(method, url)):
            models._download("embedding", {})
        self.assertEqual(fetched, ["bad.invalid", "ok.invalid"])
        self.assertEqual(target.read_bytes(), data)

    def test_voice_accepts_only_pinned_bundle_and_mirror_variants(self):
        from tools import build_windows

        for model in models.MODELS.values():
            name = model["file"]
            expected = {model["sha256"], *model.get("compatible_sha256", ())}
            self.assertEqual(expected, {build_windows.VOICE_SHA256[name]}
                             | build_windows.VOICE_COMPATIBLE_SHA256.get(name, set()))

        fixture = b"verified original export"
        meta = {"sha256": "0" * 64, "size": len(fixture),
                "compatible_sha256": (hashlib.sha256(fixture).hexdigest(),)}
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=fixture))) as client, \
                patch.object(models.httpx, "stream", side_effect=lambda method, url, **_: client.stream(method, url)):
            self.assertEqual(models._verified_payload("https://model.invalid/fixture", meta, "fixture"), fixture)
