"""Provider deadline and pre-header cancellation regression checks."""
import asyncio
import unittest
from unittest.mock import patch

import httpx

import app.main as bridge
from app import ollama_client as client
from app.runtime_state import active_inference_requests
from provider_fixture import ProviderResponse, make_ollama_response
from test_generate_route import granite_payload, decode_ndjson


class ProviderBaseline(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(bridge, "ENABLE_STREAMING", True))
        self.enterContext(patch.object(bridge, "granite_request_is_authorized", return_value=True))
        self.enterContext(patch.object(bridge, "QUEUE_HEARTBEAT_SECONDS", 0.01))
        self.enterContext(patch.dict("os.environ", {"OLLAMA_MODEL": "gemma4:latest"}))

    def post(self, *, stream=True, buffered=True):
        return bridge.app.test_client().post(
            "/generate", buffered=buffered, json={**granite_payload(), "stream": stream},
        )

    def tearDown(self):
        self.assertEqual(bridge.INFERENCE_QUEUE.snapshot().active_requests, 0)
        self.assertEqual(active_inference_requests(), 0)

    def test_buffered_requires_positive_completion(self):
        for fields in ({"done": True}, {}, {"done": False}, {"done": 1}, {"done": "true"},
                       {"done": False, "done_reason": "length"}, {"done": True, "error": "private"}):
            with self.subTest(fields=fields):
                provider = make_ollama_response({**fields, "message": {"content": "answer"}})
                with patch.object(httpx.AsyncClient, "stream", return_value=provider):
                    response = self.post(stream=False)
                if fields.get("done") is True and "error" not in fields:
                    self.assertEqual(response.json["output_text"], "answer")
                else:
                    self.assertEqual(response.status_code, 502)
                    self.assertEqual(response.json["error"]["type"], "invalid_model_response")
                    self.assertNotIn("private", response.get_data(as_text=True))
                self.assertEqual(provider.close_calls, 1)

    def test_invalid_finish_reasons_never_publish_success_or_final_text(self):
        for fields in ({"done_reason": "cancelled"}, {"done_reason": "error"},
                       {"done_reason": "unknown"}, {"stop_reason": "error"},
                       {"done_reason": "stop", "stop_reason": "length"},
                       {"done_reason": False, "stop_reason": "stop"}):
            for stream in (False, True):
                with self.subTest(fields=fields, stream=stream):
                    provider = make_ollama_response({
                        "done": True, **fields, "message": {"content": "discard this"},
                    })
                    with patch.object(httpx.AsyncClient, "stream", return_value=provider):
                        response = self.post(stream=stream)
                    self.assertEqual(response.status_code, 200 if stream else 502)
                    self.assertNotIn("discard this", response.get_data(as_text=True))
                    if stream:
                        events = decode_ndjson(response)
                        self.assertEqual([e["type"] for e in events], ["started", "error"])
                        failure = events[-1]
                    else:
                        failure = response.json
                    self.assertEqual(failure["error"]["type"], "invalid_model_response")
                    self.assertEqual(provider.close_calls, 1)

    def test_fallback_stop_reason_cannot_authorize_tool_calls(self):
        call = {"function": {"name": "lookup", "arguments": {}}}
        tool = {"name": "lookup", "parameters": {"type": "object"}}
        for stream in (False, True):
            provider = make_ollama_response({
                "done": True, "stop_reason": "stop", "message": {"content": "", "tool_calls": [call]},
            })
            with (self.subTest(stream=stream),
                  patch.object(httpx.AsyncClient, "stream", return_value=provider),
                  self.assertRaises(client.OllamaCallError) as failure):
                if stream:
                    list(client.call_ollama_chat_stream("fixture", [], tools=[tool]).events(1))
                else:
                    client.call_ollama_chat("fixture", [], tools=[tool])
            self.assertEqual(failure.exception.kind, "invalid_response")
            self.assertEqual(provider.close_calls, 1)

    def test_buffered_body_has_a_size_limit(self):
        provider = ProviderResponse([b"1234", b"5678"])
        with patch.object(httpx.AsyncClient, "stream", return_value=provider), \
                patch.object(client, "_MAX_STREAM_BODY_BYTES", 5):
            response = self.post(stream=False)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json["telemetry"]["model_output_bytes"], 8)
        self.assertEqual(provider.close_calls, 1)

    def test_activity_cannot_restart_generation_budget(self):
        for stream in (False, True):
            elapsed = 0

            def chunks():
                nonlocal elapsed
                for _ in range(5):
                    elapsed += 1
                    yield b'{"message":{"thinking":"private","content":""},"done":false}\n'
                yield b'{"message":{"content":"too late"},"done":true}\n'

            provider = ProviderResponse(chunks())
            with patch.object(httpx.AsyncClient, "stream", return_value=provider), \
                    patch.object(client, "OLLAMA_TIMEOUT_SECONDS", 3), \
                    patch.object(client, "time") as clock:
                clock.monotonic.side_effect = lambda: elapsed
                result = self.post(stream=stream)
            self.assertEqual(elapsed, 3)
            self.assertEqual(result.status_code, 200 if stream else 504)
            if stream:
                events = decode_ndjson(result)
                self.assertEqual([e["type"] for e in events], ["started", "error"])
            failure = events[-1] if stream else result.json
            self.assertEqual(failure["error"]["type"], "model_timeout")
            self.assertGreater(failure["telemetry"]["model_output_bytes"], 0)
            self.assertNotIn("private", result.get_data(as_text=True))
            self.assertEqual(provider.close_calls, 1)

    def test_stream_commits_before_connect_and_cancels_pending_headers(self):
        order = []

        class Connecting(ProviderResponse):
            async def __aenter__(self):
                order.append("provider")
                try:
                    await asyncio.Event().wait()
                finally:
                    order.append("cancelled")

        with patch.object(httpx.AsyncClient, "stream", return_value=Connecting()):
            response = self.post(buffered=False)
            try:
                self.assertEqual(next(response.response), b"\n")
                self.assertEqual(order, [])
                self.assertEqual(next(response.response), b"\n")
                self.assertEqual(order, ["provider"])
            finally:
                response.close()
        self.assertEqual(order, ["provider", "cancelled"])

    def test_silent_body_times_out_even_if_heartbeat_is_longer(self):
        class Silent(ProviderResponse):
            async def aiter_bytes(self):
                yield b'{"message":{"content":"partial"},"done":false}\n'
                await asyncio.Event().wait()

        for stream in (False, True):
            provider = Silent()
            with patch.object(httpx.AsyncClient, "stream", return_value=provider), \
                    patch.object(bridge, "QUEUE_HEARTBEAT_SECONDS", 10), \
                    patch.object(client, "OLLAMA_TIMEOUT_SECONDS", 0.15):
                result = self.post(stream=stream)
            if stream:
                events = decode_ndjson(result)
                self.assertEqual([e["type"] for e in events], ["started", "delta", "error"])
                self.assertEqual(events[-1]["error"]["type"], "model_timeout")
            else:
                self.assertEqual(result.status_code, 504)
            self.assertEqual(provider.close_calls, 1)
