import unittest
from unittest.mock import patch

from app import config, context, maintenance
from app.eye import engine


class ModelEffortsTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "defaults": {"chat": "provider::a", "maintain": "provider::a", "vision": "provider::a"},
            "model_efforts": {
                "chat": {"provider::a": "low", "provider::b": "high"},
                "maintain": {"provider::a": "medium"},
                "vision": {"provider::a": "none"},
                "embed": {"provider::a": "max"},
            },
            "llm": {"base_url": "https://models.invalid/v1", "api_key": "fake", "model": "a", "agent_effort": "xhigh"},
        }

    def test_settings_are_scoped_by_role_and_model(self):
        self.assertEqual(config.model_effort(self.cfg, "chat"), "low")
        self.assertEqual(config.model_effort(self.cfg, "chat", "provider::b"), "high")
        self.assertEqual(config.model_effort(self.cfg, "chat", "provider::c"), "default")
        self.assertEqual(config.model_effort(self.cfg, "maintain"), "medium")
        self.assertEqual(config.model_effort(self.cfg, "vision"), "none")
        self.assertEqual(config.model_effort(self.cfg, "embed", "provider::a"), "default")
        self.cfg["defaults"]["chat"] = "provider::b"
        self.assertEqual(config.model_effort(self.cfg, "chat"), "high")
        self.cfg["defaults"]["chat"] = "provider::a"
        self.assertEqual(config.model_effort(self.cfg, "chat"), "low")

    def test_legacy_level_is_only_used_for_default_chat(self):
        self.cfg.pop("model_efforts")
        self.assertEqual(config.model_effort(self.cfg, "chat"), "xhigh")
        self.assertEqual(config.model_effort(self.cfg, "chat", "provider::b"), "default")
        self.assertEqual(config.model_effort(self.cfg, "maintain"), "default")

    def test_chat_and_maintenance_use_different_levels(self):
        messages = [{"role": "user", "content": "hello"}]
        with patch("app.upstream.complete", return_value={}) as complete:
            context.main_complete(messages, self.cfg)
            self.assertEqual(complete.call_args.args[3]["reasoning_effort"], "low")
            maintenance.chat(messages, self.cfg)
            self.assertEqual(complete.call_args.args[3]["reasoning_effort"], "medium")

    def test_vision_translates_level_for_each_protocol(self):
        target = {"base_url": "https://models.invalid/v1", "api_key": "fake", "model": "a", "effort": "none"}
        for protocol, expected in (
            ("openai", {"reasoning_effort": "none"}),
            ("responses", {"reasoning": {"effort": "none"}}),
            ("anthropic", {"output_config": {"effort": "low"}}),
        ):
            with self.subTest(protocol=protocol):
                _, _, body = engine.build_request(dict(target, protocol=protocol), "system", [], "color", [engine.PROBE])
                self.assertEqual({key: body[key] for key in expected}, expected)
