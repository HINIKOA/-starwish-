import json
import unittest

import httpx

from app import upstream
from app.eye import engine


def model(protocol="openai", base=upstream.OPENCODE_GO_BASE):
    return {"engine": "frame", "protocol": protocol, "base_url": base, "api_key": "test-key",
            "model": "test-vision", "compose": "grid", "video_mode": "images", "ready": True}


class EyeProbeTest(unittest.IsolatedAsyncioTestCase):
    def test_opencode_headers_are_scoped_and_stable(self):
        for protocol in ("openai", "responses"):
            for sid in ("eye-session-a", "eye-session-a", "eye-session-b"):
                with self.subTest(protocol=protocol, sid=sid):
                    _, headers, _ = engine.build_request(model(protocol), "", [], "color", [engine.PROBE],
                                                         session_id=sid)
                    self.assertEqual(headers["x-opencode-session"], sid)
                    self.assertTrue(headers["User-Agent"].startswith("StarWish/"))
            _, headers, _ = engine.build_request(model(protocol, "https://other.invalid/v1"), "", [], "color",
                                                 [engine.PROBE], session_id="eye-session-a")
            self.assertNotIn("x-opencode-session", headers)

    async def check_probe(self, protocol, payload, expected, *, sse):
        def mock(request):
            body = json.loads(request.content)
            self.assertGreater(body.get("max_output_tokens", body.get("max_tokens")), 20)
            if protocol != "anthropic":
                self.assertTrue(request.headers["x-opencode-session"])
            if sse:
                events = "".join(f"data: {json.dumps(event)}\n\n" for event in payload)
                return httpx.Response(200, text=events, headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
            info = await engine.preflight(model(protocol), client)
        self.assertEqual(info["ok"], not expected)
        self.assertIn(expected, info["reason"])

    async def test_chat_differentiates_probe_results(self):
        for content, finish_reason, expected in (
            ("red", "stop", ""),
            ("blue", "stop", "未答对"),
            ("", "stop", "没有返回可见文本"),
            ("red", "length", "输出达到上限"),
        ):
            with self.subTest(content=content, finish_reason=finish_reason):
                event = {"choices": [{"delta": {"content": content, "reasoning_content": "not an answer"},
                                      "finish_reason": finish_reason}]}
                await self.check_probe("openai", [event], expected, sse=True)

    async def test_responses_and_anthropic_detect_output_limits(self):
        response = {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
        for protocol, payload, sse in (
            ("responses", [{"type": "response.incomplete", "response": response}], True),
            ("responses", response, False),
            ("anthropic", [{"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}], True),
            ("anthropic", {"stop_reason": "max_tokens", "content": []}, False),
        ):
            with self.subTest(protocol=protocol, sse=sse):
                await self.check_probe(protocol, payload, "输出达到上限", sse=sse)

        filtered = {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}
        await self.check_probe("responses", [{"type": "response.incomplete", "response": filtered}],
                               "没有返回可见文本", sse=True)
