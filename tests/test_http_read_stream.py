import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import config, http_read, providers, proxy, sync


class FixtureStream(httpx.AsyncByteStream):
    def __init__(self, chunks, interrupted=False):
        self.chunks = chunks
        self.interrupted = interrupted
        self.closed = False

    async def __aiter__(self):
        for piece in self.chunks:
            yield piece
        if self.interrupted:
            raise httpx.RemoteProtocolError("synthetic peer disconnected")

    async def aclose(self):
        self.closed = True


class HttpReadStreamTest(unittest.TestCase):
    def client(self, protocol, http_handler):
        app = FastAPI()
        app.include_router(proxy.router)
        cfg = copy.deepcopy(config.DEFAULT_CONFIG)
        cfg["llm"].update(protocol=protocol, base_url="https://upstream.invalid/v1")
        cfg["proxy"].update(proxy_key="synthetic-proxy-token", inject=False)
        cfg["core"].update(chat_commands=False, natural_commands=False)
        async_client = httpx.AsyncClient
        transport = httpx.MockTransport(http_handler)
        patches = (
            patch.object(proxy.config, "load_config", return_value=cfg),
            patch.object(proxy.httpx, "AsyncClient", side_effect=lambda **kw: async_client(transport=transport, **kw)),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        client = TestClient(app, headers={"Authorization": "Bearer synthetic-proxy-token"})
        self.addCleanup(client.close)
        return client

    @staticmethod
    def frames(response):
        pieces = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
        assert pieces.count("[DONE]") == 1
        return [json.loads(s) for s in pieces if s != "[DONE]"]

    def test_openai_disconnect_preserves_complete_frames_but_not_partial_frame(self):
        stream = FixtureStream([
            b'data: {"choices":[{"delta":{"content":"hello"}}]}\r\n\r\n',
            b'data: {"choices":[{"delta":',
        ], interrupted=True)
        calls = []

        def send(request):
            calls.append(request.method)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

        with patch.object(proxy, "_log") as archive:
            response = self.client("openai", send).post("/v1/chat/completions", json={"stream": True})
        self.assertEqual(response.status_code, 200)
        frames = self.frames(response)
        self.assertEqual(frames[0]["choices"][0]["delta"]["content"], "hello")
        self.assertEqual(frames[1]["error"]["type"], "upstream_error")
        self.assertEqual(calls, ["POST"])
        archive.assert_not_called()
        self.assertTrue(stream.closed)

    def test_translated_eof_without_terminal_is_an_error(self):
        stream = FixtureStream([b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'])
        send = lambda _: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)
        with patch.object(proxy, "_log") as archive:
            response = self.client("responses", send).post("/v1/chat/completions", json={"stream": True})
        frames = self.frames(response)
        self.assertEqual(frames[-1]["error"]["type"], "upstream_error")
        self.assertFalse(any(c.get("finish_reason") == "stop" for f in frames for c in f.get("choices", [])))
        archive.assert_not_called()
        self.assertTrue(stream.closed)

    def test_normal_openai_stream_uses_exactly_one_terminal_frame(self):
        stream = FixtureStream([
            b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
            b"data: [DONE]\n",
            b"\n",
        ])
        send = lambda _: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)
        with patch.object(proxy, "_log") as archive:
            response = self.client("openai", send).post("/v1/chat/completions", json={"stream": True})
        self.assertEqual(len(self.frames(response)), 1)
        self.assertTrue(response.content.endswith(b"data: [DONE]\n\n"))
        self.assertTrue(stream.closed)
        archive.assert_called_once()
        self.assertEqual(archive.call_args.args[2], "ok")

    def test_opening_stream_connection_error_returns_502_without_retry(self):
        send = Mock(side_effect=httpx.ConnectError("synthetic network error"))
        response = self.client("openai", send).post("/v1/chat/completions", json={"stream": True})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"]["type"], "upstream_error")
        send.assert_called_once()

    def test_proxy_models_retries_a_transient_status(self):
        send = Mock(side_effect=[httpx.Response(503), httpx.Response(200, json={"data": [{"id": "mock"}]})])
        with patch.object(http_read.asyncio, "sleep", new_callable=AsyncMock) as wait:
            response = self.client("openai", send).get("/v1/models")
        self.assertEqual(response.json(), {"data": [{"id": "mock"}]})
        self.assertEqual(send.call_count, 2)
        wait.assert_awaited_once_with(0.2)

    def test_provider_list_retries_timeout_and_429_with_bounded_backoff(self):
        upstream = [
            httpx.ReadTimeout("fixture timeout"),
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"data": [{"id": "model"}]},
                           request=httpx.Request("GET", "https://fixture.invalid/v1/models")),
        ]
        with patch.object(providers.httpx, "get", side_effect=upstream) as get, patch.object(http_read.time, "sleep") as wait:
            result = providers.list_models("https://fixture.invalid/v1", "synthetic-key")
        self.assertEqual(get.call_count, 3)
        self.assertEqual([c.args for c in wait.call_args_list], [(0.2,), (1,)])
        self.assertEqual(result["models"][0]["id"], "model")

    def test_safe_read_does_not_retry_permanent_errors_or_long_retry_after(self):
        for response in (httpx.Response(401), httpx.Response(429, headers={"Retry-After": "3600"})):
            send = Mock(return_value=response)
            self.assertIs(http_read.read_with_retry(send), response)
            send.assert_called_once()

    def test_webdav_retries_reads_but_not_mutations(self):
        dav = sync.WebDAV("https://fixture.invalid/dav")
        busy = SimpleNamespace(status_code=503, headers={}, close=Mock())
        ok = SimpleNamespace(status_code=200, headers={}, content=b"fixture")
        with patch.object(sync.requests, "request", side_effect=(busy, ok)) as req, patch.object(http_read.time, "sleep"):
            self.assertEqual(dav.get("file.zip"), b"fixture")
            self.assertEqual([call.args[0] for call in req.call_args_list], ["GET", "GET"])
        busy.close.assert_called_once()
        with patch.object(sync.requests, "request", return_value=busy) as req:
            with self.assertRaises(RuntimeError):
                dav.put("file.zip", b"fixture")
            req.assert_called_once()
