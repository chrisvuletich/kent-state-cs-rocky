from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

import httpx
from provider_fixture import ProviderResponse

from app import ollama_client
from app.ollama_client import OllamaCallError, call_ollama_chat_stream


def encode_event(event):
    return json.dumps(
        event,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8") + b"\n"


def deltas_for(stream):
    events = stream.events(10)
    first = next(events)
    if first is not ollama_client.STREAM_STARTED:
        raise AssertionError("Expected provider to open immediately")
    return events


def successful_body(*, include_thinking=False):
    first_message = {"role": "assistant", "content": "Olá "}
    if include_thinking:
        first_message["thinking"] = "private reasoning"
    return b"".join((
        encode_event({
            "model": "gemma4:latest",
            "message": first_message,
            "done": False,
        }),
        encode_event({
            "model": "gemma4:latest",
            "message": {"role": "assistant", "content": "🪨"},
            "done": False,
        }),
        encode_event({
            "model": "gemma4:latest",
            "message": {"role": "assistant", "content": ""},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 4,
            "eval_count": 2,
        }),
    ))


class OllamaStreamingClientTests(unittest.TestCase):
    def test_text_only_stream_rejects_call_before_emitting_its_text(self):
        for text in ("", "partial answer"):
            for done in (True, False):
                with self.subTest(text=text, done=done):
                    frame = {"message": {"content": text, "tool_calls": [{"function": {"name": "lookup"}}]}, "done": done}
                    response = ProviderResponse([encode_event(frame)])
                    with patch.object(httpx.AsyncClient, "stream", return_value=response):
                        stream = call_ollama_chat_stream("model", [])
                        with self.assertRaises(OllamaCallError) as caught:
                            next(deltas_for(stream))
                    self.assertEqual(caught.exception.kind, "invalid_response")
                    self.assertEqual(response.close_calls, 1)

    def test_length_reason_does_not_excuse_missing_done_or_malformed_content(self):
        for frame in (
            {"message": {"content": ""}, "done": False, "done_reason": "length"},
            {"message": {}, "done": True, "done_reason": "length"},
            {"message": {"content": None}, "done": True, "done_reason": "length"},
            {"message": {"content": ""}, "done": True, "done_reason": "stop"},
        ):
            with self.subTest(frame=frame):
                response = ProviderResponse([encode_event(frame)])
                with patch.object(httpx.AsyncClient, "stream", return_value=response):
                    stream = call_ollama_chat_stream("gemma4:latest", [{"role": "user", "content": "Hello"}])
                    with self.assertRaises(OllamaCallError) as raised:
                        list(deltas_for(stream))
                self.assertEqual(raised.exception.kind, "invalid_response")
                self.assertEqual(response.close_calls, 1)

    def test_readiness_requires_vision_capability_when_image_input_is_enabled(self):
        tags = Mock()
        tags.json.return_value = {
            "models": [{"name": "gemma4:latest"}],
        }
        details = Mock()
        details.json.return_value = {
            "capabilities": ["completion", "vision"],
        }
        with (
            patch.object(
                httpx,
                "get",
                return_value=tags,
            ) as get,
            patch.object(
                httpx,
                "post",
                return_value=details,
            ) as post,
        ):
            self.assertTrue(ollama_client.check_ollama_readiness(
                "gemma4:latest",
                require_vision=True,
            ))

        post.assert_called_once_with(
            ollama_client.OLLAMA_BASE_URL + "/api/show",
            json={"model": "gemma4:latest"},
            trust_env=False,
            timeout=ollama_client.OLLAMA_READY_TIMEOUT_SECONDS,
        )
        get.assert_not_called()

        details.json.return_value = {"capabilities": ["completion"]}
        with (
            patch.object(httpx, "get", return_value=tags),
            patch.object(httpx, "post", return_value=details),
        ):
            self.assertFalse(ollama_client.check_ollama_readiness(
                "gemma4:latest",
                require_vision=True,
            ))

    def test_readiness_uses_direct_network_and_handles_transport_failure(self):
        with patch.object(httpx, "get", side_effect=httpx.ConnectError("unavailable")) as get:
            self.assertFalse(ollama_client.check_ollama_readiness("fixture"))
            self.assertFalse(get.call_args.kwargs["trust_env"])
        with patch.object(httpx, "post", side_effect=httpx.ReadTimeout("unavailable")) as post:
            self.assertFalse(ollama_client.check_ollama_readiness("fixture", require_tools=True))
            self.assertFalse(post.call_args.kwargs["trust_env"])

    def test_readiness_requires_thinking_and_any_other_enabled_capabilities(self):
        details = Mock()
        with patch.object(httpx, "post", return_value=details):
            for caps, vision, expected in [
                (["vision"], False, False), (["thinking"], False, False),
                (["thinking", "tools"], False, True), (["thinking", "tools", "vision"], True, True),
            ]:
                with self.subTest(caps=caps, vision=vision):
                    details.json.return_value = {"capabilities": caps}
                    self.assertEqual(ollama_client.check_ollama_readiness(
                        "model", require_vision=vision, require_thinking=True, require_tools=True,
                    ), expected)

    def test_streams_split_utf8_chunks_and_collects_final_telemetry(self):
        body = successful_body(include_thinking=True)
        emoji_index = body.index("🪨".encode("utf-8"))
        response = ProviderResponse([
            body[:emoji_index + 1],
            body[emoji_index + 1:],
        ])

        with patch.object(httpx.AsyncClient, "stream", return_value=response) as post:
            stream = call_ollama_chat_stream(
                "gemma4:latest",
                [{"role": "user", "content": "Hello"}],
                {"num_predict": 20},
                "medium",
            )
            deltas = list(deltas_for(stream))

        self.assertEqual(deltas, ["Olá ", "🪨"])
        self.assertTrue(stream.thinking_present)
        self.assertEqual(stream.telemetry, {
            "model_input_bytes": len(post.call_args.kwargs["content"]),
            "model_output_bytes": len(body),
            "provider": {
                "actual_model": "gemma4:latest",
                "stop_reason": "stop",
                "prompt_eval_count": 4,
                "eval_count": 2,
            },
        })
        self.assertEqual(response.close_calls, 1)

        request_payload = json.loads(post.call_args.kwargs["content"])
        self.assertEqual(request_payload, {
            "model": "gemma4:latest",
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": True,
            "options": {"num_predict": 20},
            "think": "medium",
        })
        self.assertEqual(post.call_args.args[0], "POST")
        self.assertEqual(
            post.call_args.kwargs["headers"],
            {"Content-Type": "application/json", "Accept-Encoding": "identity"},
        )

    def test_stream_accepts_crlf_and_a_final_line_without_newline(self):
        lines = successful_body().splitlines()
        body = b"\r\n".join(lines)
        response = ProviderResponse([body])

        with patch.object(httpx.AsyncClient, "stream", return_value=response):
            stream = call_ollama_chat_stream(
                "gemma4:latest",
                [{"role": "user", "content": "Hello"}],
            )

            self.assertEqual(list(deltas_for(stream)), ["Olá ", "🪨"])
        self.assertEqual(stream.telemetry["model_output_bytes"], len(body))

    def test_stream_is_single_use(self):
        response = ProviderResponse([successful_body()])
        with patch.object(httpx.AsyncClient, "stream", return_value=response):
            stream = call_ollama_chat_stream(
                "gemma4:latest",
                [{"role": "user", "content": "Hello"}],
            )

            self.assertEqual(list(deltas_for(stream)), ["Olá ", "🪨"])
        with self.assertRaisesRegex(RuntimeError, "only be consumed once"):
            list(deltas_for(stream))

    def test_pre_stream_http_failure_is_sanitized_and_closed(self):
        response = ProviderResponse(status_code=504)
        with (
            patch.object(httpx.AsyncClient, "stream", return_value=response),
            self.assertRaises(OllamaCallError) as raised,
        ):
            stream = call_ollama_chat_stream("gemma4:latest", [])
            list(stream.events(10))

        self.assertEqual(raised.exception.kind, "timeout")
        self.assertEqual(raised.exception.telemetry["model_output_bytes"], 0)
        self.assertEqual(response.close_calls, 1)

    def test_midstream_timeout_is_sanitized_and_closed(self):
        wrapped_timeout = httpx.ReadTimeout("private provider details")
        response = ProviderResponse([
            encode_event({
                "message": {"role": "assistant", "content": "Partial"},
                "done": False,
            }),
            wrapped_timeout,
        ])
        with patch.object(httpx.AsyncClient, "stream", return_value=response):
            stream = call_ollama_chat_stream(
                "gemma4:latest",
                [{"role": "user", "content": "Hello"}],
            )

            iterator = deltas_for(stream)
        self.assertEqual(next(iterator), "Partial")
        with self.assertRaises(OllamaCallError) as raised:
            next(iterator)

        self.assertEqual(raised.exception.kind, "timeout")
        self.assertNotIn("private provider details", str(raised.exception))
        self.assertEqual(response.close_calls, 1)

    def test_malformed_or_incomplete_provider_streams_fail_closed(self):
        invalid_bodies = (
            b"not-json\n",
            b'{"message":{"content":"\\ud800"},"done":true}\n',
            encode_event(["not", "an", "object"]),
            encode_event({"error": "private provider failure"}),
            encode_event({
                "message": {"role": "assistant", "content": "No done"},
                "done": False,
            }),
            encode_event({
                "message": {"role": "assistant", "content": ""},
                "done": True,
            }),
            encode_event({
                "message": {"role": "assistant", "content": 12},
                "done": False,
            }),
        )
        for body in invalid_bodies:
            with self.subTest(body=body):
                response = ProviderResponse([body])
                with patch.object(
                    httpx.AsyncClient,
                    "stream",
                    return_value=response,
                ):
                    stream = call_ollama_chat_stream(
                        "gemma4:latest",
                        [{"role": "user", "content": "Hello"}],
                    )

                    with self.assertRaises(OllamaCallError) as raised:
                        list(deltas_for(stream))
                self.assertEqual(raised.exception.kind, "invalid_response")
                self.assertEqual(response.close_calls, 1)

    def test_stream_line_and_total_body_limits_fail_closed(self):
        for setting, limit in (
            ("_MAX_STREAM_LINE_BYTES", 8),
            ("_MAX_STREAM_BODY_BYTES", 8),
        ):
            with self.subTest(setting=setting):
                response = ProviderResponse([b"123456789"])
                with (
                    patch.object(ollama_client, setting, limit),
                    patch.object(
                        httpx.AsyncClient,
                        "stream",
                        return_value=response,
                    ),
                ):
                    stream = call_ollama_chat_stream(
                        "gemma4:latest",
                        [{"role": "user", "content": "Hello"}],
                    )
                    with self.assertRaises(OllamaCallError) as raised:
                        list(deltas_for(stream))

                self.assertEqual(raised.exception.kind, "invalid_response")
                self.assertEqual(response.close_calls, 1)


if __name__ == "__main__":
    unittest.main()
