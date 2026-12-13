from __future__ import annotations

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from mongita import MongitaClientMemory
from openai.types.responses import ResponseStreamEvent
from pydantic import TypeAdapter


ROOT = Path(__file__).resolve().parents[2]
API_ROCKY_DIR = ROOT / "api-rocky"
MODULE_PATH = API_ROCKY_DIR / "api.py"
IMAGE_INPUT_FIXTURE = ROOT / "run-test" / "fixtures" / "responses_image_input.json"
STREAM_EVENT_ADAPTER = TypeAdapter(ResponseStreamEvent)


def encode_ndjson_events(events):
    return [
        json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"
        for event in events
    ]


def make_granite_event_stream(
    api,
    events,
    *,
    include_started=True,
    heartbeat_count=0,
):
    upstream_response = Mock()
    upstream_response.close = Mock()
    private_events = list(events)
    if include_started:
        private_events.insert(0, {
            "type": "started",
            "model": api.INFERENCE_MODEL,
        })
    private_lines = [b"\n"] * heartbeat_count
    private_lines.extend(encode_ndjson_events(private_events))
    stream = api.GraniteEventStream(
        upstream_response,
        iter(private_lines),
        [0],
        api.INFERENCE_MODEL,
    )
    return stream, upstream_response


def decode_sse_events(response):
    events = []
    for frame in response.get_data(as_text=True).strip().split("\n\n"):
        if frame == ": keepalive":
            continue
        lines = frame.splitlines()
        if len(lines) != 2:
            raise AssertionError(f"Invalid SSE frame: {frame!r}")
        event_type = lines[0].removeprefix("event: ")
        event = json.loads(lines[1].removeprefix("data: "))
        if event.get("type") != event_type:
            raise AssertionError("SSE event name differs from payload type.")
        events.append(event)
    return events


def granite_timeout_payload(api_module):
    return api_module.expected_granite_timeout_snapshot()


def granite_queue_payload(api_module):
    return {
        "active_requests": 0,
        "waiting_requests": 0,
        "queued_bytes": 0,
        **api_module.expected_granite_queue_limits(),
    }


def load_api_with_test_initialization_seam(environment_overrides=None):
    spec = importlib.util.spec_from_file_location(
        "api_rocky_route_contract",
        MODULE_PATH,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load api-rocky for route contract tests.")

    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(API_ROCKY_DIR))
    environment = {
        "OLLAMA_MODEL": "gemma4:latest",
        "ROCKY_APP_ENV": "test",
        "ROCKY_CHAT_API_KEY": "",
        "ROCKY_RESPONSES_RATE_LIMIT_PER_MINUTE": "10",
        "ROCKY_MODELS_RATE_LIMIT_PER_MINUTE": "120",
        "ROCKY_ENABLE_STREAMING": "false",
        "ROCKY_ENABLE_IMAGE_INPUT": "false",
        "ROCKY_MAX_IMAGES_PER_REQUEST": "4",
        "ROCKY_MAX_IMAGE_BYTES": str(4 * 1024 * 1024),
        "ROCKY_MAX_IMAGE_TOTAL_BYTES": str(6 * 1024 * 1024),
        "ROCKY_MAX_IMAGE_PIXELS": "20000000",
        "ROCKY_TELEMETRY_ENABLED": "false",
        "ROCKY_TEST_SKIP_DATABASE_INIT": "true",
    }
    environment.update(environment_overrides or {})
    try:
        with patch.dict(
            os.environ,
            environment,
        ):
            spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(API_ROCKY_DIR))
    return module


class ApiRockyRouteContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = load_api_with_test_initialization_seam()
        cls.api.app.config["TESTING"] = True
        cls.client = cls.api.app.test_client()

    def test_runtime_configuration_parsers_fail_with_setting_names(self):
        invalid_cases = (
            ("ROCKY_CHAT_API_PORT", "abc", self.api._env_int, (5003, 1, 65535)),
            (
                "ROCKY_GRANITE_TIMEOUT_SECONDS",
                "nan",
                self.api._env_float,
                (315, 0, False),
            ),
            (
                "ROCKY_REQUIRE_REQUEST_LOGGING",
                "yes",
                self.api._env_bool,
                (False,),
            ),
            (
                "ROCKY_GRANITE_URL",
                "http://user:password@granite.example:5002/generate",
                self.api._env_http_url,
                ("http://127.0.0.1:5002/generate",),
            ),
        )
        for name, value, parser, arguments in invalid_cases:
            with self.subTest(name=name):
                with (
                    patch.dict(os.environ, {name: value}),
                    self.assertRaisesRegex(RuntimeError, name),
                ):
                    parser(name, *arguments)

    def test_runtime_service_urls_reject_queries_and_fragments(self):
        for value in (
            "http://granite.example:5002/generate?tenant=one",
            "http://granite.example:5002/generate#internal",
        ):
            with self.subTest(value=value):
                with (
                    patch.dict(os.environ, {"ROCKY_GRANITE_URL": value}),
                    self.assertRaisesRegex(RuntimeError, "ROCKY_GRANITE_URL"),
                ):
                    self.api._env_http_url(
                        "ROCKY_GRANITE_URL",
                        "http://127.0.0.1:5002/generate",
                    )

    def test_generation_client_timeout_must_cover_queue_and_model_runtime(self):
        with self.assertRaisesRegex(
            RuntimeError,
            "ROCKY_GRANITE_TIMEOUT_SECONDS must cover",
        ):
            load_api_with_test_initialization_seam({
                "ROCKY_GRANITE_TIMEOUT_SECONDS": "284",
                "ROCKY_OLLAMA_TIMEOUT_SECONDS": "150",
                "ROCKY_GRANITE_QUEUE_WAIT_SECONDS": "120",
            })

        configured = load_api_with_test_initialization_seam({
            "ROCKY_GRANITE_TIMEOUT_SECONDS": "285",
            "ROCKY_OLLAMA_TIMEOUT_SECONDS": "150",
            "ROCKY_GRANITE_QUEUE_WAIT_SECONDS": "120",
        })
        self.assertEqual(configured.GRANITE_TIMEOUT_SECONDS, 285)

    def test_rate_limit_policy_defaults_and_validation(self):
        self.assertEqual(self.api.RESPONSES_RATE_LIMIT_PER_MINUTE, 10)
        self.assertEqual(self.api.MODELS_RATE_LIMIT_PER_MINUTE, 120)

        invalid_values = (
            ("ROCKY_RESPONSES_RATE_LIMIT_PER_MINUTE", "0"),
            ("ROCKY_MODELS_RATE_LIMIT_PER_MINUTE", "not-an-integer"),
        )
        for name, value in invalid_values:
            with self.subTest(name=name):
                with self.assertRaisesRegex(RuntimeError, name):
                    load_api_with_test_initialization_seam({name: value})

    def test_phase_zero_feature_flags_default_off_with_bounded_image_limits(self):
        self.assertFalse(self.api.ENABLE_STREAMING)
        self.assertFalse(self.api.ENABLE_IMAGE_INPUT)
        self.assertEqual(self.api.DEFAULT_REASONING_EFFORT, "medium")
        self.assertEqual(self.api.MAX_OUTPUT_TOKENS, 8192)
        self.assertEqual(self.api.MAX_IMAGE_OUTPUT_TOKENS, 12288)
        self.assertEqual(self.api.MAX_CONTEXT_TOKENS, 65536)
        self.assertEqual(self.api.MAX_IMAGES_PER_REQUEST, 4)
        self.assertEqual(self.api.MAX_IMAGE_BYTES, 4 * 1024 * 1024)
        self.assertEqual(self.api.MAX_IMAGE_TOTAL_BYTES, 6 * 1024 * 1024)
        self.assertEqual(self.api.MAX_IMAGE_PIXELS, 20_000_000)
        self.assertEqual(self.api.MAX_IMAGE_TOTAL_PIXELS, 40_000_000)

    def test_phase_zero_feature_configuration_fails_closed(self):
        invalid_values = (
            ("ROCKY_ENABLE_STREAMING", "yes"),
            ("ROCKY_ENABLE_IMAGE_INPUT", "1"),
            ("ROCKY_MAX_IMAGES_PER_REQUEST", "0"),
            ("ROCKY_MAX_IMAGES_PER_REQUEST", "17"),
            ("ROCKY_MAX_IMAGE_BYTES", "not-an-integer"),
            ("ROCKY_MAX_IMAGE_TOTAL_BYTES", "0"),
            ("ROCKY_MAX_IMAGE_PIXELS", "0"),
            ("ROCKY_MAX_IMAGE_TOTAL_PIXELS", "0"),
            ("ROCKY_MAX_CONTEXT_TOKENS", "65537"),
            ("ROCKY_DEFAULT_REASONING_EFFORT", "maximum"),
        )
        for name, value in invalid_values:
            with self.subTest(name=name):
                with self.assertRaisesRegex(RuntimeError, name):
                    load_api_with_test_initialization_seam({name: value})

        with self.assertRaisesRegex(
            RuntimeError,
            "ROCKY_MAX_IMAGE_TOTAL_BYTES must be at least ROCKY_MAX_IMAGE_BYTES",
        ):
            load_api_with_test_initialization_seam({
                "ROCKY_MAX_IMAGE_BYTES": "200",
                "ROCKY_MAX_IMAGE_TOTAL_BYTES": "100",
            })

        with self.assertRaisesRegex(
            RuntimeError,
            "ROCKY_MAX_IMAGE_TOTAL_PIXELS must be at least ROCKY_MAX_IMAGE_PIXELS",
        ):
            load_api_with_test_initialization_seam({
                "ROCKY_MAX_IMAGE_PIXELS": "200",
                "ROCKY_MAX_IMAGE_TOTAL_PIXELS": "100",
            })

        with self.assertRaisesRegex(
            RuntimeError,
            "ROCKY_MAX_IMAGE_OUTPUT_TOKENS",
        ):
            load_api_with_test_initialization_seam({
                "ROCKY_MAX_OUTPUT_TOKENS": "8192",
                "ROCKY_MAX_IMAGE_OUTPUT_TOKENS": "4096",
            })

        with self.assertRaisesRegex(RuntimeError, "ROCKY_MAX_CONTEXT_TOKENS"):
            load_api_with_test_initialization_seam({
                "ROCKY_MAX_OUTPUT_TOKENS": "8192",
                "ROCKY_MAX_IMAGE_OUTPUT_TOKENS": "65537",
                "ROCKY_MAX_CONTEXT_TOKENS": "65536",
            })

        with self.assertRaisesRegex(RuntimeError, "ROCKY_MAX_REQUEST_BYTES"):
            load_api_with_test_initialization_seam({
                "ROCKY_ENABLE_IMAGE_INPUT": "true",
            })

        enabled = load_api_with_test_initialization_seam({
            "ROCKY_ENABLE_IMAGE_INPUT": "true",
            "ROCKY_MAX_REQUEST_BYTES": str(10 * 1024 * 1024),
        })
        self.assertTrue(enabled.ENABLE_IMAGE_INPUT)

    def test_mongodb_rate_limiter_initialization_creates_ttl_index(self):
        collection = Mock()
        with (
            patch.object(self.api, "DB_BACKEND", "mongodb"),
            patch.object(self.api, "rate_limit_windows_col", collection),
            patch.object(self.api, "rate_limiter", None),
            patch.object(self.api, "ensure_rate_limit_ttl_index") as ensure_ttl,
        ):
            self.api.initialize_rate_limiter()

            ensure_ttl.assert_called_once_with(collection)
            self.assertIsInstance(
                self.api.rate_limiter,
                self.api.FixedWindowRateLimiter,
            )

    def test_development_bypass_has_a_non_secret_rate_limit_identity(self):
        with (
            patch.object(
                self.api,
                "development_auth_bypass_enabled",
                return_value=True,
            ),
        ):
            key_doc = self.api.get_key_doc("unused")

        self.assertEqual(
            key_doc["key_id"],
            self.api.DEVELOPMENT_BYPASS_KEY_ID,
        )
        self.assertNotEqual(key_doc["key_id"], key_doc["api-key"])

    def test_production_secret_validation_rejects_placeholders(self):
        with self.assertRaisesRegex(RuntimeError, "ROCKY_GRANITE_TOKEN"):
            self.api._require_production_secret(
                "ROCKY_GRANITE_TOKEN",
                "replace-with-a-long-random-granite-token",
            )

    def test_post_v1_responses_reaches_generation_handler(self):
        with (
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"owner_id": "route-contract-user", "is_active": True},
            ),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "route-contract-reply",
                    "model": "route-contract-model",
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "route contract prompt",
                    "store": False,
                },
                headers={"Authorization": "Bearer route-contract-key"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["object"], "response")
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["model"], self.api.PUBLIC_MODEL)
        self.assertEqual(payload["output_text"], "route-contract-reply")
        self.assertEqual(
            payload["output"][0]["content"][0]["text"],
            "route-contract-reply",
        )
        request_ai.assert_called_once()

    def test_token_limited_responses_preserve_partial_text_usage_and_context(self):
        for streaming in (False, True):
            for text in ("", "Partial answer"):
                with self.subTest(streaming=streaming, text=text):
                    telemetry = {"provider": {
                        "stop_reason": "length", "prompt_eval_count": 10, "eval_count": 300,
                    }}
                    upstream = Mock(status_code=200)
                    upstream.json.return_value = {
                        "output_text": text, "model": self.api.INFERENCE_MODEL,
                        "metadata": {}, "telemetry": telemetry,
                    }
                    stream, stream_response = make_granite_event_stream(self.api, [
                        *([{"type": "delta", "text": text}] if text else []),
                        {"type": "completed", "metadata": {}, "telemetry": telemetry},
                    ])
                    with (
                        patch.object(self.api, "ENABLE_STREAMING", True),
                        patch.object(self.api, "get_key_doc", return_value={"owner_id": "limit-user"}),
                        patch.object(self.api.requests, "post", return_value=upstream) as post,
                        patch.object(self.api, "request_ai_stream", return_value=stream) as stream_request,
                        patch.object(self.api, "save_response_context") as save_context,
                        patch.object(self.api, "finish_telemetry_interaction", return_value=True) as finish,
                    ):
                        response = self.client.post(
                            "/v1/responses",
                            json={"model": self.api.PUBLIC_MODEL, "input": "Hello",
                                  "max_output_tokens": 300, "stream": streaming},
                            headers={"Authorization": "Bearer valid-key"}, buffered=True,
                        )
                    self.assertEqual(response.status_code, 200)
                    if streaming:
                        events = decode_sse_events(response)
                        for event in events:
                            STREAM_EVENT_ADAPTER.validate_python(event)
                        self.assertEqual(events[-1]["type"], "response.incomplete")
                        self.assertEqual([e["sequence_number"] for e in events], list(range(len(events))))
                        data = events[-1]["response"]
                        stream_request.assert_called_once()
                        self.assertEqual(stream_request.call_args.args[0]["max_output_tokens"], 300)
                        stream_response.close.assert_called_once()
                    else:
                        data = response.get_json()
                        post.assert_called_once()
                        self.assertEqual(post.call_args.kwargs["json"]["max_output_tokens"], 300)
                    self.assertEqual(data["status"], "incomplete")
                    self.assertEqual(data["incomplete_details"], {"reason": "max_output_tokens"})
                    self.assertEqual(data["output_text"], text)
                    self.assertEqual(data["output"][0]["status"], "incomplete")
                    self.assertEqual(data["usage"]["output_tokens"], 300)
                    context = save_context.call_args.args[2]
                    self.assertEqual([m["role"] for m in context], ["user", "assistant"] if text else ["user"])
                    self.assertEqual(finish.call_args.args[1], "failed")
                    self.assertEqual(finish.call_args.kwargs["error_type"], "max_output_tokens")

    def test_token_limited_web_turns_keep_failed_history_without_empty_assistant(self):
        for streaming in (False, True):
            for text in ("", "Partial answer"):
                with self.subTest(streaming=streaming, text=text):
                    stream, _response = make_granite_event_stream(self.api, [
                        *([{"type": "delta", "text": text}] if text else []),
                        {"type": "completed", "metadata": {},
                         "telemetry": {"provider": {"stop_reason": "length", "eval_count": 300}}},
                    ])
                    with (
                        patch.object(self.api, "ENABLE_STREAMING", True),
                        patch.object(self.api, "get_key_doc", return_value={"owner_id": "student-one"}),
                        patch.object(self.api, "should_use_web_history", return_value=True),
                        patch.object(self.api, "get_chat_user_context", return_value={"user_id": "student-one"}),
                        patch.object(self.api, "get_or_create_conversation", return_value="conversation-one"),
                        patch.object(self.api, "load_recent_messages", return_value=[]),
                        patch.object(self.api, "save_message", side_effect=["user-one", "assistant-one"]) as save,
                        patch.object(self.api, "update_message_status") as update,
                        patch.object(self.api, "request_ai_stream", return_value=stream),
                        patch.object(self.api, "request_ai", return_value={
                            "output_text": text, "model": self.api.INFERENCE_MODEL,
                            "metadata": {}, "_telemetry": {"stop_reason": "length", "eval_count": 300},
                        }),
                        patch.object(self.api, "finish_telemetry_interaction", return_value=True),
                    ):
                        response = self.client.post(
                            "/v1/responses", json={"model": self.api.PUBLIC_MODEL, "input": "Hello", "stream": streaming},
                            headers={"Authorization": "Bearer valid-key"}, buffered=True,
                        )
                    self.assertEqual(response.status_code, 200)
                    data = decode_sse_events(response)[-1]["response"] if streaming else response.get_json()
                    self.assertEqual(data["status"], "incomplete")
                    self.assertEqual(data["conversation_id"], "conversation-one")
                    self.assertTrue(data["message_stored"])
                    update.assert_called_once_with("conversation-one", "student-one", "user-one", "failed")
                    self.assertEqual(save.call_count, 2 if text else 1)
                    if text:
                        self.assertEqual(save.call_args.kwargs["status"], "failed")
                        self.assertEqual(save.call_args.kwargs["content"], text)

    def test_json_api_key_is_not_accepted(self):
        response = self.client.post(
            "/v1/responses",
            json={
                "api-key": "body-only-key",
                "model": self.api.PUBLIC_MODEL,
                "input": "route contract prompt",
                "store": False,
            },
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "invalid_api_key",
        )

    def test_public_model_alias_maps_to_configured_inference_model(self):
        payload = self.api._build_granite_payload({
            "model": self.api.PUBLIC_MODEL,
            "instructions": "Be concise.",
            "input": [{"role": "user", "content": "Hello"}],
        })

        self.assertEqual(payload["model"], self.api.INFERENCE_MODEL)
        self.assertEqual(payload["input"][0]["role"], "system")
        self.assertEqual(payload["input"][1]["role"], "user")
        self.assertEqual(payload["max_output_tokens"], self.api.MAX_OUTPUT_TOKENS)

    def test_unknown_public_model_is_rejected_before_generation(self):
        with (
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": "arbitrary-model", "input": "Hello", "store": False},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 400)
        request_ai.assert_not_called()

    def test_invalid_gateway_fields_are_rejected_before_generation(self):
        with (
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            for extra in (
                {"store": "false"},
                {"conversation_id": ["not", "a", "string"]},
                {"instructions": "   "},
                {"reasoning": {"effort": "low", "summary": "detailed"}},
            ):
                response = self.client.post(
                    "/v1/responses",
                    json={"model": self.api.PUBLIC_MODEL, "input": "Hello", **extra},
                    headers={"Authorization": "Bearer valid-key"},
                )
                self.assertEqual(response.status_code, 400)

        request_ai.assert_not_called()

    def test_buffered_functions_use_responses_shape_and_preserve_order(self):
        api = self.api
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "get_key_doc", return_value={"key_id": "test"}),
              patch.object(api.requests, "post") as provider):
            provider.return_value.status_code = 200
            for text in ("", "Checking."):
                provider.return_value.json.return_value = {
                    "output_text": text, "metadata": {"requested_effort": None, "effective_effort": "medium", "thinking_present": True},
                    "telemetry": {"provider": {"stop_reason": "stop"}},
                    "tool_calls": [{"function": {"name": "lookup", "arguments": {"room": i}}} for i in (1, 2)],
                }
                result = self.client.post("/v1/responses", headers={"Authorization": "Bearer test"},
                    json={"model": api.PUBLIC_MODEL, "input": "Find rooms", "tools": [tool], "store": False})
                self.assertEqual(result.status_code, 200)
                items = result.json["output"]
                self.assertEqual([i["type"] for i in items], (["message"] if text else []) + ["function_call"] * 2)
                calls = items[-2:]
                self.assertEqual([json.loads(c["arguments"]) for c in calls], [{"room": 1}, {"room": 2}])
                self.assertEqual(len({c[k] for k in ("call_id", "id") for c in calls}), 4)
                self.assertEqual(result.json["tools"], [tool])
                self.assertEqual(result.json["tool_choice"], "auto")

    def test_calls_require_normal_stop_on_both_transports(self):
        api = self.api
        body = {"model": api.PUBLIC_MODEL, "input": "Find room", "store": False,
                "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}]}
        headers = {"Authorization": "Bearer test"}
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "get_key_doc", return_value={"key_id": "test"}),
              patch.object(api.requests, "post") as post,
              patch.object(api, "request_ai_stream") as stream):
            post.return_value.status_code = 200
            for reason in (None, "cancelled", "length", "stop"):
                with self.subTest(reason=reason):
                    terminal = {"tool_calls": [{"function": {"name": "lookup", "arguments": {}}}],
                                "metadata": {"requested_effort": None, "effective_effort": "medium", "thinking_present": False},
                                "telemetry": {"provider": {} if reason is None else {"stop_reason": reason}}}
                    post.return_value.json.return_value = {**terminal, "output_text": ""}
                    stream.return_value, _ = make_granite_event_stream(api, [{"type": "completed", **terminal}])
                    buffered = self.client.post("/v1/responses", headers=headers, json=body)
                    events = decode_sse_events(self.client.post("/v1/responses", headers=headers, json={**body, "stream": True}))
                    self.assertEqual(any("arguments" in e["type"] for e in events), reason == "stop")
                    if reason not in ("length", "stop"):
                        self.assertEqual((buffered.status_code, buffered.json["error"]["code"]), (502, "invalid_model_response"))
                        self.assertEqual((events[-1]["type"], events[-1]["code"]), ("error", "invalid_model_response"))
                    else:
                        for result in (buffered.json, events[-1]["response"]):
                            self.assertEqual(result["status"], "completed" if reason == "stop" else "incomplete")
                            self.assertEqual(any(i["type"] == "function_call" for i in result["output"]), reason == "stop")

    def test_disabled_functions_preserve_history_and_allow_images(self):
        api = self.api
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        body = {"model": api.PUBLIC_MODEL, "input": "Hello", "tools": [tool], "tool_choice": "none"}
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_IMAGE_INPUT", True), patch.object(api, "MAX_CONTEXT_CHARS", 64)):
            history = api.normalize_input_messages("Earlier message")
            payload, _, omitted, retained = api.build_granite_payload_with_context(body, history)
            self.assertEqual((omitted, retained), (0, history))
            self.assertNotIn("tools", payload)
            self.assertTrue(api.validate_public_request({**body, "tools": [{"type": "invalid"}]}))
            images = []
            body["input"] = json.loads(IMAGE_INPUT_FIXTURE.read_text())["input"]
            self.assertIsNone(api.validate_public_request(body, images))
            payload, *_ = api.build_granite_payload_with_context(body, validated_images=images)
            self.assertTrue(api.messages_contain_images(payload["input"]))
            self.assertNotIn("tools", payload)
            stored = history + [{"type": "function_call", "call_id": "c", "name": "lookup", "arguments": "{}"},
                                {"type": "function_call_output", "call_id": "c", "output": "Room"}]
            with patch.object(api, "MAX_CONTEXT_CHARS", 4096), self.assertRaisesRegex(api.ToolError, "image history"):
                api.build_granite_payload_with_context(body, stored, images)

    def test_reference_keywords_only_rejected_in_schema_positions(self):
        api = self.api
        for key in ("$ref", "$dynamicRef", "$recursiveRef"):
            with self.subTest(key=key):
                schema = {"type": "object", "properties": {key: {"enum": [{key: "literal"}]}}}
                body = {"tools": [{"type": "function", "name": "lookup", "parameters": schema}]}
                self.assertEqual(api.active_tools(body, "qwen4:35b-a3b-q4_K_M"), body["tools"])
                schema["properties"][key] = {key: "#"}
                with self.assertRaisesRegex(api.ToolError, "references"):
                    api.active_tools(body, "qwen4:35b-a3b-q4_K_M")

    def test_stored_and_stateless_function_results_and_owner_isolation(self):
        api = self.api
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        def post(body, key="mine"):
            return self.client.post("/v1/responses", headers={"Authorization": "Bearer " + key},
                                    json={"model": api.PUBLIC_MODEL, **body})
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "responses_col", MongitaClientMemory().db.responses),
              patch.object(api, "get_key_doc", side_effect=lambda key: {"key_id": key}),
              patch.object(api, "request_ai") as generate):
            generate.return_value = {"output_text": "Checking", "tool_calls": [
                {"function": {"name": "lookup", "arguments": {"n": n}}} for n in [1, 2]]}
            first = post({"input": "Find rooms", "tools": [tool]})
            self.assertEqual(first.status_code, 200)
            parent = {"previous_response_id": first.json["id"]}
            outputs = [{"type": "function_call_output", "call_id": c["call_id"], "output": "Room"}
                       for c in first.json["output"] if c["type"] == "function_call"]
            generate.reset_mock()
            for bad in ("Go on", outputs[:1], [outputs[0], outputs[0]], [{**outputs[0], "call_id": "unknown"}]):
                self.assertEqual(post({**parent, "input": bad}).status_code, 400)
            self.assertEqual(post({**parent, "input": outputs}, "other").status_code, 404)
            generate.assert_not_called()
            generate.return_value = {"output_text": "Room"}
            final = post({**parent, "input": outputs})
            self.assertEqual(final.status_code, 200)
            stored_input = generate.call_args.args[0]["input"]
            again = post({"previous_response_id": final.json["id"], "input": outputs})
            self.assertEqual(again.status_code, 400)
            replay = post({"store": False, "input": [
                {"role": "user", "content": "Find rooms"}, *first.json["output"], *outputs]})
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(generate.call_args.args[0]["input"], stored_input)
            self.assertNotIn("tools", generate.call_args.args[0])
            with patch.object(api, "MAX_CONTEXT_CHARS", sum(len(json.dumps(o)) for o in outputs)):
                self.assertEqual(post({**parent, "input": outputs}).status_code, 400)

    def test_public_streamed_functions_are_ordered_storable_and_sdk_compatible(self):
        api = self.api
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "get_key_doc", return_value={"key_id": "test"}),
              patch.object(api, "save_response_context") as save):
            for text, count, reason in [("", 1, "stop"), ("Checking", 2, "stop"), ("Hi", 0, "stop"), ("", 0, "length")]:
                with self.subTest(text=text, count=count, reason=reason):
                    calls = [{"function": {"name": "lookup", "arguments": {"n": n}}} for n in range(count)]
                    terminal = {"type": "completed", "tool_calls": calls,
                                "metadata": {"requested_effort": None, "effective_effort": "medium", "thinking_present": False},
                                "telemetry": {"provider": {"stop_reason": reason}}}
                    stream, _ = make_granite_event_stream(api, ([{"type": "delta", "text": text}] if text else []) + [terminal])
                    with patch.object(api, "request_ai_stream", return_value=stream):
                        response = self.client.post("/v1/responses", headers={"Authorization": "Bearer test"},
                            json={"model": api.PUBLIC_MODEL, "input": "Find rooms", "tools": [tool], "stream": True}, buffered=True)
                    events = decode_sse_events(response)
                    for i, event in enumerate(events):
                        STREAM_EVENT_ADAPTER.validate_python(event)
                        self.assertEqual(event["sequence_number"], i)
                    self.assertEqual(events[-1]["type"], "response.incomplete" if reason == "length" else "response.completed")
                    output = events[-1]["response"]["output"]
                    self.assertEqual(output, [e["item"] for e in events if e["type"] == "response.output_item.done"])
                    expected_types = (["message"] if text or reason == "length" else []) + ["function_call"] * count
                    self.assertEqual([item["type"] for item in output], expected_types)
                    for delta in (e for e in events if e["type"] == "response.function_call_arguments.delta"):
                        item = output[delta["output_index"]]
                        self.assertEqual((delta["delta"], delta["item_id"]), (item["arguments"], item["id"]))
                        self.assertIn(item, save.call_args.args[2])

    def test_streamed_call_only_turn_and_streamed_followup(self):
        api = self.api
        meta = {"requested_effort": None, "effective_effort": "medium", "thinking_present": False}
        fn = {"name": "lookup", "arguments": {}}
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "get_key_doc", return_value={"key_id": "test"}),
              patch.object(api, "responses_col", MongitaClientMemory().db.responses),
              patch.object(api, "request_ai_stream") as send):
            def turn(body, frames):
                send.return_value, _ = make_granite_event_stream(api, frames)
                result = self.client.post("/v1/responses", headers={"Authorization": "Bearer test"}, buffered=True,
                    json={"model": api.PUBLIC_MODEL, "stream": True, **body})
                return decode_sse_events(result)
            complete = {"type": "completed", "telemetry": {"provider": {"stop_reason": "stop"}}, "metadata": meta}
            first = turn({"tools": [tool], "input": "Find room"}, [{**complete, "tool_calls": [{"function": fn}]}])
            self.assertEqual([e["type"] for e in first], ["response.created", "response.in_progress",
                "response.output_item.added", "response.function_call_arguments.delta",
                "response.function_call_arguments.done", "response.output_item.done", "response.completed"])
            answer = first[-1]["response"]
            result = {"type": "function_call_output", "call_id": answer["output"][0]["call_id"], "output": "MAPLE-731"}
            final = turn({"previous_response_id": answer["id"], "input": [result]},
                         [{"type": "delta", "text": "MAPLE-731"}, complete])
            self.assertEqual(final[-1]["response"]["output_text"], "MAPLE-731")
            self.assertIn(result, send.call_args.args[0]["input"])
            for bad in [complete, {**complete, "tool_calls": [{"function": {**fn, "name": "unknown"}}]}]:
                failed = turn({"tools": [tool], "input": "Find room"}, [bad])
                self.assertEqual(failed[-1]["type"], "error")
                self.assertFalse(any("arguments" in event["type"] for event in failed))

    def test_tool_json_redacted_in_all_audit_copies_not_live_data(self):
        api = self.api
        encoded = json.dumps({"room": 12, "nested": [{"api_key": "synthetic-secret"}]})
        items = [{"type": "function_call", "arguments": encoded}, {"type": "function_call_output", "output": encoded}]
        request = {"input": items}
        with patch.object(api, "telemetry_store") as store:
            api.finish_telemetry_interaction({}, "completed", response_payload={"output": items})
            response = store.record_terminal.call_args.kwargs["terminal_record"]["response"]["body"]
        for copy in (api.telemetry_request_record(request)["body"]["input"], api.telemetry_model_input_record(request)["input"], response["output"]):
            self.assertNotIn("synthetic-secret", str(copy))
            for field, item in zip(("arguments", "output"), copy):
                self.assertEqual(json.loads(item[field]), {"room": 12, "nested": [{"api_key": "[REDACTED]"}]})
        self.assertEqual([items[0]["arguments"], items[1]["output"]], [encoded, encoded])
        self.assertEqual(api.redact_tool_json("Room 12", arguments=False), "Room 12")
        self.assertEqual(api.redact_tool_json('{"password":"oops"', arguments=True), "[REDACTED]")

    def test_malformed_function_schema_returns_field_specific_400(self):
        api = self.api
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "get_key_doc", return_value={"key_id": "test"}),
              patch.object(api, "request_ai") as dispatch):
            for fields, path in [
                ({"properties": []}, "properties"), ({"required": True}, "required"),
                ({"required": ["a", "a"]}, "required"), ({"properties": {"a": {"items": 1}}}, "properties.a.items"),
                ({"additionalProperties": 1}, "additionalProperties"), ({"properties": {"a": {"type": "unknown"}}}, "properties.a.type"),
            ]:
                tool = {"type": "function", "name": "lookup", "parameters": {"type": "object", **fields}}
                result = self.client.post("/v1/responses", headers={"Authorization": "Bearer test"},
                    json={"model": api.PUBLIC_MODEL, "input": "Hi", "tools": [tool]})
                self.assertEqual(result.status_code, 400)
                self.assertEqual(result.json["error"]["param"], "tools[0].parameters." + path)
            dispatch.assert_not_called()

    def test_tool_validation_is_bounded_before_dispatch(self):
        api = self.api
        fn = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        with patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"):
            base = {"model": api.PUBLIC_MODEL, "input": "Hi", "store": False, "tools": [fn]}
            for extra, param in [
                ({"tools": [fn, fn]}, "tools[1].name"), ({"tools": [fn] * 17}, "tools"),
                ({"tools": [{**fn, "description": "x" * 32768}]}, "tools"),
                ({"tools": [{**fn, "parameters": {"type": "object", "$ref": "#"}}]}, "tools[0].parameters"),
                ({"tools": [{**fn, "strict": True}]}, "tools[0].strict"),
                ({"tool_choice": "required"}, "tool_choice"), ({"parallel_tool_calls": 1}, "parallel_tool_calls"),
                ({"stream": True}, "stream"),
            ]:
                with self.subTest(param=param):
                    self.assertEqual(api.validate_public_request({**base, **extra})["param"], param)
            self.assertIsNone(api.validate_public_request({**base, "tools": []}))
            self.assertIsNone(api.validate_public_request({**base, "tool_choice": "none"}))

    def test_reasoning_errors_are_field_specific_and_never_dispatch(self):
        with (
            patch.object(self.api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
            patch.object(self.api, "get_key_doc", return_value={"key_id": "key"}),
            patch.object(self.api, "request_ai") as buffered,
            patch.object(self.api, "request_ai_stream") as streaming,
        ):
            for value, param, code in [
                (None, "reasoning", "invalid_type"), ("low", "reasoning", "invalid_type"),
                ({}, "reasoning.effort", "missing_required_parameter"),
                ({"effort": []}, "reasoning.effort", "invalid_type"),
                ({"effort": True}, "reasoning.effort", "invalid_type"),
                ({"effort": "max"}, "reasoning.effort", "invalid_value"),
                ({"effort": "low", "summary": "detailed"}, "reasoning.summary", "unsupported_parameter"),
                ({"effort": "low", "extra": 1}, "reasoning.extra", "unsupported_parameter"),
            ]:
                with self.subTest(value=value):
                    result = self.client.post("/v1/responses", headers={"Authorization": "Bearer test"},
                        json={"model": self.api.PUBLIC_MODEL, "input": "Hi", "stream": True, "reasoning": value})
                    self.assertEqual(result.status_code, 400)
                    self.assertEqual((result.json["error"]["param"], result.json["error"]["code"]), (param, code))
            buffered.assert_not_called()
            streaming.assert_not_called()

    def test_reasoning_not_enabled_by_public_alias_or_on_unverified_quant(self):
        with (patch.object(self.api, "PUBLIC_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(self.api, "INFERENCE_MODEL", "qwen4:another-quant")):
            self.assertEqual(self.api.model_capabilities()["supported_reasoning_efforts"], [])
            err = self.api.validate_public_request({
                "model": self.api.PUBLIC_MODEL, "input": "Hi", "reasoning": {"effort": "low"},
            })
            self.assertEqual((err["param"], err["code"]), ("reasoning", "unsupported_parameter"))

    def test_qwen_discovery_requires_matching_live_bridge_policy(self):
        with (patch.object(self.api, "get_key_doc", return_value={"key_id": "key"}),
              patch.object(self.api, "_discovery_valid_until", 0),
              patch.object(self.api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(self.api, "fetch_granite_readiness") as fetch):
            policy = self.api.generation_policy_capabilities()
            old = {k: v for k, v in policy.items() if k != "supported_reasoning_efforts"}
            for status, generation, expected in [(200, old, 503), (503, policy, 503), (200, policy, 200)]:
                with self.subTest(status=status, generation=generation):
                    fetch.return_value = status, {"model": self.api.INFERENCE_MODEL, "capabilities": {"generation": generation}}
                    result = self.client.get("/v1/models", headers={"Authorization": "Bearer test"})
                    self.assertEqual(result.status_code, expected)
                    if expected == 200:
                        meta = result.json["data"][0]["metadata"]
                        self.assertEqual(meta["supported_reasoning_efforts"], ["none", "low", "medium", "high", "xhigh"])
                        self.assertEqual(meta["default_reasoning_effort"], "medium")

    def test_discovery_and_readiness_agree_on_advertised_features(self):
        api = self.api
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_IMAGE_INPUT", True), patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "_discovery_valid_until", 0), patch.object(api, "api_keys_col", Mock()),
              patch.object(api, "get_key_doc", return_value={"key_id": "key"}),
              patch.object(api, "fetch_granite_readiness") as fetch):
            caps = {"generation": api.generation_policy_capabilities(), "supports_streaming": True,
                    "supports_image_input": True, "image_limits": api.image_limit_capabilities()}
            bridge = {"model": api.INFERENCE_MODEL, "queue": granite_queue_payload(api),
                      "timeouts": granite_timeout_payload(api)}
            for mismatch in ({"supports_image_input": False}, {"image_limits": {}}, {"supports_streaming": False}, {}):
                with self.subTest(mismatch=mismatch):
                    fetch.return_value = 200, {**bridge, "capabilities": {**caps, **mismatch}}
                    expected = 503 if mismatch else 200
                    self.assertEqual(self.client.get("/ready").status_code, expected)
                    self.assertEqual(self.client.get("/v1/models", headers={"Authorization": "Bearer test"}).status_code, expected)
            # Even during the discovery TTL, /ready reports a new failure immediately.
            fetch.return_value = 503, {}
            self.assertEqual(self.client.get("/ready").status_code, 503)

    def test_discovery_coalesces_probes_expires_and_retries_failures(self):
        from concurrent.futures import Future, ThreadPoolExecutor
        from threading import Event

        api = self.api
        joined = Event()
        class ObservedFuture(Future):
            def result(self, timeout=None):
                joined.set()
                return super().result(timeout=3)

        def slow_probe():
            self.assertTrue(joined.wait(3))
            return 200, {"model": api.INFERENCE_MODEL, "capabilities": {"generation": api.generation_policy_capabilities()}}

        with (patch.object(api, "_discovery_valid_until", 0), patch.object(api, "Future", ObservedFuture),
              patch.object(api.time, "monotonic", return_value=10) as clock,
              patch.object(api, "fetch_granite_readiness", side_effect=slow_probe) as fetch,
              ThreadPoolExecutor(max_workers=2) as pool):
            calls = [pool.submit(api.discovery_bridge_ready) for _ in range(2)]
            self.assertTrue(all(call.result(timeout=5) for call in calls))
            self.assertTrue(api.discovery_bridge_ready())
            fetch.assert_called_once()
            clock.return_value += api.DISCOVERY_TTL_SECONDS
            fetch.side_effect = [api.requests.Timeout(), (503, {}), slow_probe()]
            self.assertFalse(api.discovery_bridge_ready())
            self.assertFalse(api.discovery_bridge_ready())
            self.assertTrue(api.discovery_bridge_ready())
            self.assertEqual(fetch.call_count, 4)

    def test_old_or_mismatched_bridge_cannot_confirm_a_qwen_override(self):
        api = self.api
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "get_key_doc", return_value={"key_id": "key"}),
              patch.object(api.requests, "post") as post,
              patch.object(api, "save_response_context") as save):
            body = {"model": api.PUBLIC_MODEL, "input": "Hello", "reasoning": {"effort": "none"}}
            headers = {"Authorization": "Bearer test"}
            for meta in ({}, {"requested_effort": "none", "effective_effort": "medium", "thinking_present": True}):
                with self.subTest(meta=meta):
                    post.return_value.status_code = 200
                    post.return_value.json.return_value = {"output_text": "BLUE", "metadata": meta}
                    result = self.client.post("/v1/responses", json=body, headers=headers)
                    self.assertEqual(result.status_code, 502)
                    self.assertEqual(result.json["error"]["code"], "invalid_model_response")
                    stream, _ = make_granite_event_stream(api, [
                        {"type": "delta", "text": "BLUE"},
                        {"type": "completed", "telemetry": {}, "metadata": meta},
                    ])
                    with patch.object(api, "request_ai_stream", return_value=stream):
                        result = self.client.post("/v1/responses", json={**body, "stream": True}, headers=headers, buffered=True)
                    events = decode_sse_events(result)
                    self.assertEqual((events[-1]["type"], events[-1]["code"]), ("error", "invalid_model_response"))
                    self.assertNotIn("response.completed", [e["type"] for e in events])
            save.assert_not_called()

    def test_reasoning_is_scoped_to_one_turn_and_only_safe_metadata_is_logged(self):
        api = self.api
        headers = {"Authorization": "Bearer test"}
        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "get_key_doc", return_value={"key_id": "key-one"}),
              patch.object(api, "finish_telemetry_interaction", return_value=True) as finish,
              patch.object(api, "save_response_context") as save,
              patch.object(api, "load_response_context") as load):
            meta = {"requested_effort": "none", "effective_effort": "none", "thinking_present": False, "thinking": "secret trace"}
            with patch.object(api, "request_ai", return_value={"output_text": "BLUE", "metadata": meta}) as send:
                first = self.client.post("/v1/responses", headers=headers, json={
                    "model": api.PUBLIC_MODEL, "input": "Remember blue", "reasoning": {"effort": "none"}})
            self.assertEqual(first.status_code, 200)
            self.assertEqual(send.call_args.args[0]["reasoning"], {"effort": "none"})
            self.assertEqual(first.json["reasoning"], {"effort": "none"})
            self.assertEqual(finish.call_args.kwargs["additional_fields"]["reasoning"], {
                "requested_effort": "none", "effective_effort": "none", "ollama_think": False, "thinking_present": False,
            })
            saved_history = save.call_args.args[2]
            self.assertNotIn("reasoning", str(saved_history))
            self.assertNotIn("secret trace", str(saved_history) + str(finish.call_args) + first.get_data(as_text=True))
            load.return_value = saved_history
            stream, _ = make_granite_event_stream(api, [
                {"type": "delta", "text": "BLUE"},
                {"type": "completed", "telemetry": {}, "metadata": {
                    "requested_effort": None, "effective_effort": "medium", "thinking_present": True, "thinking": "secret trace"}},
            ])
            with patch.object(api, "request_ai_stream", return_value=stream) as send_stream:
                second = self.client.post("/v1/responses", headers=headers, buffered=True, json={
                    "model": api.PUBLIC_MODEL, "input": "Which color?", "stream": True,
                    "previous_response_id": first.json["id"], "store": False})
            self.assertEqual(second.status_code, 200)
            self.assertNotIn("reasoning", send_stream.call_args.args[0])
            events = decode_sse_events(second)
            self.assertEqual(events[-1]["type"], "response.completed")
            for e in (events[0], events[1], events[-1]):
                self.assertEqual(e["response"]["reasoning"], {"effort": "medium"})
            self.assertEqual(finish.call_args.kwargs["additional_fields"]["reasoning"], {
                "requested_effort": None, "effective_effort": "medium", "ollama_think": "high", "thinking_present": True,
            })
            self.assertNotIn("secret trace", str(finish.call_args) + second.get_data(as_text=True))

    def test_streaming_is_rejected_while_public_rollout_flag_is_disabled(self):
        with (
            patch.object(self.api, "ENABLE_STREAMING", False),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "store": False,
                    "stream": True,
                },
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["param"], "stream")
        self.assertEqual(
            response.get_json()["error"]["code"],
            "unsupported_parameter",
        )
        request_ai.assert_not_called()

    def test_streaming_translates_granite_ndjson_to_sdk_compatible_sse(self):
        limiter = Mock()
        limiter.consume.return_value = self.api.RateLimitDecision(
            allowed=True,
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
            remaining_requests=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE - 1,
            retry_after_seconds=30,
        )
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Hello "},
                {"type": "delta", "text": "Rocky!"},
                {
                    "type": "completed",
                    "telemetry": {
                        "model_input_bytes": 120,
                        "model_output_bytes": 60,
                        "provider": {
                            "actual_model": self.api.INFERENCE_MODEL,
                            "prompt_eval_count": 3,
                            "eval_count": 2,
                        },
                    },
                    "metadata": {"source": "ollama"},
                },
            ],
        )
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ) as request_stream,
            patch.object(self.api, "save_response_context") as save_context,
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Say hello.",
                    "stream": True,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=True,
            )

        events = decode_sse_events(response)
        parsed = [STREAM_EVENT_ADAPTER.validate_python(event) for event in events]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "text/event-stream")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertEqual(response.headers["X-Accel-Buffering"], "no")
        self.assertEqual(
            response.headers["x-ratelimit-limit-requests"],
            str(self.api.RESPONSES_RATE_LIMIT_PER_MINUTE),
        )
        self.assertEqual(
            response.headers["x-ratelimit-remaining-requests"],
            str(self.api.RESPONSES_RATE_LIMIT_PER_MINUTE - 1),
        )
        self.assertEqual(response.headers["x-ratelimit-reset-requests"], "30s")
        self.assertTrue(response.headers["x-request-id"].startswith("req_"))
        self.assertEqual([event["type"] for event in events], [
            "response.created",
            "response.in_progress",
            "response.output_item.added",
            "response.content_part.added",
            "response.output_text.delta",
            "response.output_text.delta",
            "response.output_text.done",
            "response.content_part.done",
            "response.output_item.done",
            "response.completed",
        ])
        self.assertEqual(
            [event["sequence_number"] for event in events],
            list(range(len(events))),
        )
        self.assertEqual(parsed[-1].response.output_text, "Hello Rocky!")
        self.assertEqual(parsed[-1].response.usage.input_tokens, 3)
        self.assertEqual(parsed[-1].response.usage.output_tokens, 2)
        request_stream.assert_called_once()
        model_request = request_stream.call_args.args[0]
        self.assertEqual(model_request["model"], self.api.INFERENCE_MODEL)
        context = save_context.call_args.args[2]
        self.assertEqual([message["role"] for message in context], [
            "user",
            "assistant",
        ])
        self.assertEqual(
            save_context.call_args.args[0],
            events[-1]["response"]["id"],
        )
        self.assertEqual(finish_telemetry.call_args.args[1], "completed")
        self.assertEqual(
            finish_telemetry.call_args.kwargs["response_payload"]["output_text"],
            "Hello Rocky!",
        )
        limiter.consume.assert_called_once_with(
            key_id="key-one",
            operation="responses.create",
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
        )
        upstream_response.close.assert_called_once()

    def test_streaming_pre_stream_failure_remains_json_with_real_status(self):
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=self.api.model_failure("timeout"),
            ),
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "stream": True,
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.headers["Content-Type"], "application/json")
        self.assertEqual(response.get_json()["error"]["code"], "model_timeout")

    def test_midstream_timeout_emits_terminal_error_and_logs_partial_output(self):
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Partial answer"},
                {
                    "type": "error",
                    "error": {
                        "type": "model_timeout",
                        "message": "Model request timed out.",
                    },
                },
            ],
        )
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ),
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "stream": True,
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=True,
            )

        events = decode_sse_events(response)
        STREAM_EVENT_ADAPTER.validate_python(events[-1])
        self.assertEqual(events[-1], {
            "type": "error",
            "sequence_number": 5,
            "code": "model_timeout",
            "message": "Model request timed out.",
            "param": None,
        })
        self.assertNotIn("response.completed", [event["type"] for event in events])
        terminal_call = finish_telemetry.call_args
        self.assertEqual(terminal_call.args[1], "timed_out")
        self.assertEqual(
            terminal_call.kwargs["response_payload"]["output_text"],
            "Partial answer",
        )
        upstream_response.close.assert_called_once()

    def test_queued_stream_timeout_emits_model_busy_without_completion(self):
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [{
                "type": "error",
                "error": {
                    "type": "model_busy",
                    "message": "The model is busy. Try again shortly.",
                },
            }],
            include_started=False,
            heartbeat_count=1,
        )
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ),
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "stream": True,
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=True,
            )

        events = decode_sse_events(response)
        self.assertIn(": keepalive\n\n", response.get_data(as_text=True))
        STREAM_EVENT_ADAPTER.validate_python(events[-1])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(events[-1], {
            "type": "error",
            "sequence_number": 4,
            "code": "model_busy",
            "message": "The model is busy. Try again shortly.",
            "param": None,
        })
        self.assertNotIn("response.completed", [event["type"] for event in events])
        terminal_call = finish_telemetry.call_args
        self.assertEqual(terminal_call.args[1], "failed")
        self.assertEqual(terminal_call.kwargs["error_type"], "busy")
        upstream_response.close.assert_called_once()

    def test_required_terminal_logging_failure_becomes_stream_error(self):
        granite_stream, _upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Generated answer"},
                {
                    "type": "completed",
                    "telemetry": {},
                    "metadata": {},
                },
            ],
        )
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api, "REQUIRE_REQUEST_LOGGING", True),
            patch.object(
                self.api,
                "begin_telemetry_interaction",
                return_value={"request_id": "req_stream_logging", "persisted": True},
            ),
            patch.object(self.api, "enrich_telemetry_interaction", return_value=True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ),
            patch.object(self.api, "save_response_context") as save_context,
            patch.object(self.api, "delete_response_context") as delete_context,
            patch.object(self.api, "finish_telemetry_interaction", return_value=False),
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "stream": True,
                    "store": True,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=True,
            )

        events = decode_sse_events(response)
        self.assertEqual(events[-1]["type"], "error")
        self.assertEqual(events[-1]["code"], "request_logging_unavailable")
        self.assertNotIn("response.completed", [event["type"] for event in events])
        save_context.assert_called_once()
        delete_context.assert_called_once_with(
            save_context.call_args.args[0],
            "credential:key-one",
        )

    def test_required_terminal_logging_failure_removes_buffered_context(self):
        with (
            patch.object(self.api, "REQUIRE_REQUEST_LOGGING", True),
            patch.object(
                self.api,
                "begin_telemetry_interaction",
                return_value={"request_id": "req_buffered_logging", "persisted": True},
            ),
            patch.object(self.api, "enrich_telemetry_interaction", return_value=True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Generated answer",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ),
            patch.object(self.api, "save_response_context") as save_context,
            patch.object(self.api, "delete_response_context") as delete_context,
            patch.object(self.api, "finish_telemetry_interaction", return_value=False),
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": self.api.PUBLIC_MODEL, "input": "Hello", "store": True},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "request_logging_unavailable",
        )
        save_context.assert_called_once()
        delete_context.assert_called_once_with(
            save_context.call_args.args[0],
            "credential:key-one",
        )

    def test_required_terminal_logging_failure_marks_buffered_web_history_failed(self):
        chat_context = {
            "user_id": "student-one",
            "user_email": "student@kent.edu",
            "user_name": "Student One",
        }
        with (
            patch.object(self.api, "REQUIRE_REQUEST_LOGGING", True),
            patch.object(
                self.api,
                "begin_telemetry_interaction",
                return_value={"request_id": "req_web_logging", "persisted": True},
            ),
            patch.object(self.api, "enrich_telemetry_interaction", return_value=True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(self.api, "should_use_web_history", return_value=True),
            patch.object(self.api, "get_chat_user_context", return_value=chat_context),
            patch.object(
                self.api,
                "get_or_create_conversation",
                return_value="conversation-one",
            ),
            patch.object(self.api, "load_recent_messages", return_value=[]),
            patch.object(
                self.api,
                "save_message",
                side_effect=["user-message-one", "assistant-message-one"],
            ),
            patch.object(self.api, "update_message_status") as update_status,
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Generated answer",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ),
            patch.object(self.api, "finish_telemetry_interaction", return_value=False),
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": self.api.PUBLIC_MODEL, "input": "Hello", "store": True},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["conversation_id"], "conversation-one")
        self.assertTrue(response.get_json()["message_stored"])
        self.assertEqual(
            update_status.call_args_list,
            [
                call("conversation-one", "student-one", "user-message-one", "sent"),
                call("conversation-one", "student-one", "user-message-one", "failed"),
                call("conversation-one", "student-one", "assistant-message-one", "failed"),
            ],
        )

    def test_closing_public_stream_records_disconnect_and_closes_granite(self):
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Unused"},
                {"type": "cancelled"},
            ],
        )
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ),
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "stream": True,
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=False,
            )
            response.close()

        terminal_call = finish_telemetry.call_args
        self.assertEqual(terminal_call.args[1], "failed")
        self.assertEqual(terminal_call.kwargs["error_type"], "client_disconnected")
        upstream_response.close.assert_called_once()

    def test_closing_web_stream_retains_failed_prompt_and_partial_response(self):
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Partial answer"},
                {"type": "cancelled"},
            ],
        )
        chat_context = {
            "user_id": "student-one",
            "user_email": "student@kent.edu",
            "user_name": "Student One",
        }
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(self.api, "should_use_web_history", return_value=True),
            patch.object(self.api, "get_chat_user_context", return_value=chat_context),
            patch.object(
                self.api,
                "get_or_create_conversation",
                return_value="conversation-one",
            ),
            patch.object(self.api, "load_recent_messages", return_value=[]),
            patch.object(
                self.api,
                "save_message",
                side_effect=["user-message-one", "assistant-message-one"],
            ) as save_message,
            patch.object(self.api, "update_message_status") as update_status,
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ),
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Web question",
                    "stream": True,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=False,
            )
            self.assertEqual(response.headers["X-Rocky-Conversation-Id"], "conversation-one")
            for chunk in response.response:
                chunk_text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                event = json.loads(chunk_text.splitlines()[1].removeprefix("data: "))
                if event["type"] == "response.output_text.delta":
                    break
            response.close()

        update_status.assert_called_once_with(
            "conversation-one",
            "student-one",
            "user-message-one",
            "failed",
        )
        self.assertEqual(save_message.call_count, 2)
        self.assertEqual(
            save_message.call_args_list[1].kwargs,
            {
                "conversation_id": "conversation-one",
                "user_id": "student-one",
                "role": "assistant",
                "turn_id": response.headers["x-request-id"],
                "content": "Partial answer",
                "model": self.api.INFERENCE_MODEL,
                "user_context": chat_context,
                "status": "failed",
            },
        )
        self.assertEqual(finish_telemetry.call_args.args[1], "failed")
        self.assertEqual(
            finish_telemetry.call_args.kwargs["error_type"],
            "client_disconnected",
        )
        upstream_response.close.assert_called_once()

    def test_disconnect_during_success_suffix_preserves_completion_and_marks_delivery(self):
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Finished answer"},
                {"type": "completed", "telemetry": {}, "metadata": {}},
            ],
        )
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(self.api, "request_ai_stream", return_value=granite_stream),
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
            patch.object(self.api, "record_stream_delivery") as record_delivery,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "stream": True,
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=False,
            )
            for chunk in response.response:
                chunk_text = (
                    chunk.decode("utf-8")
                    if isinstance(chunk, bytes)
                    else chunk
                )
                event = json.loads(
                    chunk_text.splitlines()[1].removeprefix("data: ")
                )
                if event["type"] == "response.output_item.done":
                    break
            response.close()

        self.assertEqual(finish_telemetry.call_args.args[1], "completed")
        record_delivery.assert_called_once_with(
            finish_telemetry.call_args.args[0],
            "client_disconnected",
        )
        upstream_response.close.assert_called_once()

    def test_all_supported_input_messages_reach_generation(self):
        with (
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "ok",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": [
                        {"role": "developer", "content": "Return JSON."},
                        {"role": "assistant", "content": "Earlier answer"},
                        {"role": "user", "content": "Current question"},
                    ],
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        model_request = request_ai.call_args.args[0]
        self.assertEqual(
            [message["role"] for message in model_request["input"]],
            ["system", "assistant", "user"],
        )

    def test_previous_response_id_prepends_stored_context(self):
        previous_context = [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "First question"}],
            },
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "First answer"}],
            },
        ]
        with (
            patch.object(self.api, "get_key_doc", return_value={"key_id": "key-one"}),
            patch.object(self.api, "load_response_context", return_value=previous_context),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Second answer",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Second question",
                    "previous_response_id": "resp_previous",
                    "store": False,
                },
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["previous_response_id"], "resp_previous")
        self.assertEqual(
            [message["role"] for message in request_ai.call_args.args[0]["input"]],
            ["user", "assistant", "user"],
        )

    def test_models_lists_only_the_configured_public_model(self):
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "get_key_doc", return_value={"key_id": "key-one"}),
        ):
            response = self.client.get(
                "/v1/models",
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"][0]["id"], self.api.PUBLIC_MODEL)
        self.assertEqual(
            response.get_json()["data"][0]["metadata"],
            {
                "default_reasoning_effort": self.api.DEFAULT_REASONING_EFFORT,
                "supported_reasoning_efforts": self.api.supported_efforts(self.api.INFERENCE_MODEL),
                "supports_buffered_function_calls": False,
                "supports_function_call_outputs": False,
                "supports_streaming_function_calls": False,
                "max_context_characters": self.api.MAX_CONTEXT_CHARS,
                "max_context_tokens": self.api.MAX_CONTEXT_TOKENS,
                "max_image_bytes": self.api.MAX_IMAGE_BYTES,
                "max_image_output_tokens": self.api.MAX_IMAGE_OUTPUT_TOKENS,
                "max_image_pixels": self.api.MAX_IMAGE_PIXELS,
                "max_image_total_bytes": self.api.MAX_IMAGE_TOTAL_BYTES,
                "max_image_total_pixels": self.api.MAX_IMAGE_TOTAL_PIXELS,
                "max_images_per_request": self.api.MAX_IMAGES_PER_REQUEST,
                "max_output_tokens": self.api.MAX_OUTPUT_TOKENS,
                "supports_image_input": True,
                "supports_instructions": True,
                "supports_previous_response_id": True,
                "supports_streaming": True,
                "model_dependent_parameters": ["frequency_penalty", "presence_penalty"],
            },
        )
        self.assertTrue(response.headers.get("x-request-id"))

    def test_models_uses_its_separate_rate_limit_policy(self):
        limiter = Mock()
        limiter.consume.return_value = self.api.RateLimitDecision(
            allowed=True,
            limit=self.api.MODELS_RATE_LIMIT_PER_MINUTE,
            remaining_requests=self.api.MODELS_RATE_LIMIT_PER_MINUTE - 1,
            retry_after_seconds=30,
        )
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "akid_models"},
            ),
        ):
            response = self.client.get(
                "/v1/models",
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        limiter.consume.assert_called_once_with(
            key_id="akid_models",
            operation="models.list",
            limit=self.api.MODELS_RATE_LIMIT_PER_MINUTE,
        )
        self.assertEqual(
            response.headers["x-ratelimit-limit-requests"],
            str(self.api.MODELS_RATE_LIMIT_PER_MINUTE),
        )
        self.assertEqual(
            response.headers["x-ratelimit-remaining-requests"],
            str(self.api.MODELS_RATE_LIMIT_PER_MINUTE - 1),
        )
        self.assertEqual(response.headers["x-ratelimit-reset-requests"], "30s")

    def test_authenticated_invalid_response_request_consumes_rate_limit(self):
        limiter = Mock()
        limiter.consume.return_value = self.api.RateLimitDecision(
            allowed=True,
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
            remaining_requests=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE - 1,
            retry_after_seconds=30,
        )
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "akid_invalid_request"},
            ),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": "unsupported-model", "input": "Hello"},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 400)
        limiter.consume.assert_called_once_with(
            key_id="akid_invalid_request",
            operation="responses.create",
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
        )
        self.assertEqual(
            response.headers["x-ratelimit-remaining-requests"],
            str(self.api.RESPONSES_RATE_LIMIT_PER_MINUTE - 1),
        )
        self.assertEqual(response.headers["x-ratelimit-reset-requests"], "30s")
        request_ai.assert_not_called()

    def test_invalid_authentication_does_not_consume_rate_limit(self):
        limiter = Mock()
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(self.api, "get_key_doc", return_value=None),
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": self.api.PUBLIC_MODEL, "input": "Hello"},
                headers={"Authorization": "Bearer invalid-key"},
            )

        self.assertEqual(response.status_code, 401)
        limiter.consume.assert_not_called()
        self.assertNotIn("x-ratelimit-limit-requests", response.headers)
        self.assertNotIn("x-ratelimit-remaining-requests", response.headers)
        self.assertNotIn("x-ratelimit-reset-requests", response.headers)

    def test_authenticated_malformed_json_consumes_rate_limit_but_health_does_not(self):
        limiter = Mock()
        limiter.consume.return_value = self.api.RateLimitDecision(
            allowed=True,
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
            remaining_requests=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE - 1,
            retry_after_seconds=30,
        )
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "akid_malformed"},
            ),
        ):
            malformed_response = self.client.post(
                "/v1/responses",
                data="{not-json",
                content_type="application/json",
                headers={"Authorization": "Bearer valid-key"},
            )
            health_response = self.client.get("/health")

        self.assertEqual(malformed_response.status_code, 400)
        self.assertEqual(health_response.status_code, 200)
        limiter.consume.assert_called_once_with(
            key_id="akid_malformed",
            operation="responses.create",
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
        )

    def test_authenticated_oversized_request_is_attributed_and_rate_limited(self):
        limiter = Mock()
        limiter.consume.return_value = self.api.RateLimitDecision(
            allowed=True,
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
            remaining_requests=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE - 1,
            retry_after_seconds=30,
        )
        original_limit = self.api.app.config["MAX_CONTENT_LENGTH"]
        self.api.app.config["MAX_CONTENT_LENGTH"] = 32
        try:
            with (
                patch.object(self.api, "rate_limiter", limiter),
                patch.object(
                    self.api,
                    "get_key_doc",
                    return_value={
                        "key_id": "akid_oversized",
                        "owner_id": "student-one",
                    },
                ),
                patch.object(
                    self.api,
                    "enrich_telemetry_interaction",
                    return_value=True,
                ) as enrich,
            ):
                response = self.client.post(
                    "/v1/responses",
                    data=b"x" * 128,
                    content_type="application/json",
                    headers={"Authorization": "Bearer valid-key"},
                )
        finally:
            self.api.app.config["MAX_CONTENT_LENGTH"] = original_limit

        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.get_json()["error"]["code"], "request_too_large")
        self.assertTrue(any(
            call.args[1].get("credential", {}).get("key_id") == "akid_oversized"
            for call in enrich.call_args_list
        ))
        limiter.consume.assert_called_once_with(
            key_id="akid_oversized",
            operation="responses.create",
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
        )

    def test_authenticated_oversized_request_fails_closed_without_rate_identity(self):
        original_limit = self.api.app.config["MAX_CONTENT_LENGTH"]
        self.api.app.config["MAX_CONTENT_LENGTH"] = 32
        try:
            with (
                patch.object(
                    self.api,
                    "get_key_doc",
                    return_value={"owner_id": "missing-key-id-student"},
                ),
                patch.object(self.api, "rate_limit_key_doc", return_value=None),
            ):
                response = self.client.post(
                    "/v1/responses",
                    data=b"x" * 128,
                    content_type="application/json",
                    headers={"Authorization": "Bearer valid-key"},
                )
        finally:
            self.api.app.config["MAX_CONTENT_LENGTH"] = original_limit

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "rate_limit_identity_unavailable",
        )

    def test_rate_limited_response_returns_openai_style_error_and_retry_after(self):
        limiter = Mock()
        limiter.consume.return_value = self.api.RateLimitDecision(
            allowed=False,
            limit=self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
            remaining_requests=0,
            retry_after_seconds=17,
        )
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "akid_limited"},
            ),
            patch.object(self.api, "request_ai") as request_ai,
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ) as finish_telemetry,
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": self.api.PUBLIC_MODEL, "input": "Hello"},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "17")
        self.assertEqual(
            response.headers["x-ratelimit-limit-requests"],
            str(self.api.RESPONSES_RATE_LIMIT_PER_MINUTE),
        )
        self.assertEqual(response.headers["x-ratelimit-remaining-requests"], "0")
        self.assertEqual(response.headers["x-ratelimit-reset-requests"], "17s")
        self.assertEqual(response.get_json()["error"], {
            "message": "Rate limit reached for this API key. Please retry shortly.",
            "type": "rate_limit_error",
            "param": None,
            "code": "rate_limit_exceeded",
        })
        request_ai.assert_not_called()
        self.assertEqual(
            finish_telemetry.call_args.kwargs["additional_fields"],
            {
                "rate_limit": {
                    "scope": "api_key",
                    "operation": "responses.create",
                    "limit": self.api.RESPONSES_RATE_LIMIT_PER_MINUTE,
                    "remaining_requests": 0,
                    "window_seconds": 60,
                    "retry_after_seconds": 17,
                }
            },
        )

    def test_rate_limit_headers_track_the_persisted_counter(self):
        collection = MongitaClientMemory()["phase4_route_contract"]["rate_limit_windows"]
        limiter = self.api.FixedWindowRateLimiter(collection, clock=lambda: 120.0)
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(self.api, "RESPONSES_RATE_LIMIT_PER_MINUTE", 2),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "akid_phase4_integration"},
            ),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            responses = [
                self.client.post(
                    "/v1/responses",
                    json={"model": "unsupported-model", "input": "Hello"},
                    headers={"Authorization": "Bearer valid-key"},
                )
                for _ in range(3)
            ]

        self.assertEqual([response.status_code for response in responses], [400, 400, 429])
        self.assertEqual(
            [response.headers["x-ratelimit-limit-requests"] for response in responses],
            ["2", "2", "2"],
        )
        self.assertEqual(
            [response.headers["x-ratelimit-remaining-requests"] for response in responses],
            ["1", "0", "0"],
        )
        self.assertEqual(
            [response.headers["x-ratelimit-reset-requests"] for response in responses],
            ["60s", "60s", "60s"],
        )
        self.assertNotIn("Retry-After", responses[0].headers)
        self.assertEqual(responses[2].headers["Retry-After"], "60")
        request_ai.assert_not_called()

    def test_rate_limit_storage_failure_is_fail_closed(self):
        limiter = Mock()
        limiter.consume.side_effect = self.api.RateLimitStoreUnavailable(
            "synthetic storage failure"
        )
        with (
            patch.object(self.api, "rate_limiter", limiter),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "akid_store_failure"},
            ),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": self.api.PUBLIC_MODEL, "input": "Hello"},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "rate_limit_unavailable",
        )
        request_ai.assert_not_called()

    def test_successful_stored_response_saves_continuation_context(self):
        with (
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "user"},
            ),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Stored answer",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ),
            patch.object(self.api, "save_response_context") as save_context,
        ):
            response = self.client.post(
                "/v1/responses",
                json={"model": self.api.PUBLIC_MODEL, "input": "Stored question"},
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        context = save_context.call_args.args[2]
        self.assertEqual([item["role"] for item in context], ["user", "assistant"])

    def test_readiness_requires_database_and_granite(self):
        database = Mock()
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {
                "supports_streaming": False,
                "supports_image_input": False,
                "generation": self.api.generation_policy_capabilities(),
            },
            "timeouts": granite_timeout_payload(self.api),
            "queue": {
                "active_requests": 1,
                "waiting_requests": 2,
                "queued_bytes": 300,
                "max_active_requests": 1,
                "max_waiting_requests": 12,
                "max_per_owner": 2,
                "max_queued_bytes": 67108864,
                "private": "must not survive",
            },
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api, "GRANITE_AUTH_TOKEN", "synthetic-granite-token"),
            patch.object(
                self.api.requests,
                "get",
                return_value=granite_response,
            ) as get,
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["dependencies"],
            {"database": True, "granite": True},
        )
        self.assertEqual(
            response.get_json()["models"],
            {
                "public": self.api.PUBLIC_MODEL,
                "inference": self.api.INFERENCE_MODEL,
                "granite": self.api.INFERENCE_MODEL,
            },
        )
        self.assertEqual(response.get_json()["streaming"], {
            "rocky_enabled": False,
            "granite_enabled": False,
        })
        self.assertEqual(response.get_json()["image_input"], {
            "rocky_enabled": False,
            "granite_enabled": False,
            "limits_match": False,
            "rocky_limits": self.api.image_limit_capabilities(),
            "granite_limits": None,
        })
        self.assertEqual(response.get_json()["capabilities"], self.api.model_capabilities())
        self.assertEqual(response.get_json()["generation"], {
            "configuration_matches": True,
            "rocky": self.api.generation_policy_capabilities(),
            "granite": self.api.generation_policy_capabilities(),
        })
        self.assertEqual(response.get_json()["queue"], {
            "active_requests": 1,
            "waiting_requests": 2,
            "queued_bytes": 300,
            "max_active_requests": 1,
            "max_waiting_requests": 12,
            "max_per_owner": 2,
            "max_queued_bytes": 67108864,
        })
        self.assertTrue(response.get_json()["queue_configuration_matches"])
        self.assertEqual(response.get_json()["timeouts"], {
            "granite_client_seconds": self.api.GRANITE_TIMEOUT_SECONDS,
            "granite": granite_timeout_payload(self.api),
            "configuration_matches": True,
        })
        self.assertEqual(
            get.call_args.kwargs["headers"],
            {"X-Rocky-Granite-Token": "synthetic-granite-token"},
        )

    def test_readiness_rejects_a_mismatched_granite_model(self):
        database = Mock()
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": "different-model:latest",
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["dependencies"]["granite"])
        self.assertEqual(
            response.get_json()["models"]["granite"],
            "different-model:latest",
        )

    def test_readiness_rejects_streaming_configuration_mismatch(self):
        database = Mock()
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {"supports_streaming": False},
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["dependencies"]["granite"])
        self.assertEqual(response.get_json()["streaming"], {
            "rocky_enabled": True,
            "granite_enabled": False,
        })

    def test_readiness_rejects_image_input_configuration_mismatch(self):
        database = Mock()
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {
                "supports_streaming": False,
                "supports_image_input": False,
            },
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["dependencies"]["granite"])
        self.assertEqual(response.get_json()["image_input"], {
            "rocky_enabled": True,
            "granite_enabled": False,
            "limits_match": False,
            "rocky_limits": self.api.image_limit_capabilities(),
            "granite_limits": None,
        })

    def test_readiness_rejects_timeout_configuration_mismatch(self):
        database = Mock()
        mismatched_timeouts = granite_timeout_payload(self.api)
        mismatched_timeouts["queue_wait_seconds"] -= 1
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {
                "supports_streaming": False,
                "supports_image_input": False,
            },
            "timeouts": mismatched_timeouts,
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["dependencies"]["granite"])
        self.assertEqual(response.get_json()["timeouts"], {
            "granite_client_seconds": self.api.GRANITE_TIMEOUT_SECONDS,
            "granite": mismatched_timeouts,
            "configuration_matches": False,
        })

    def test_readiness_rejects_queue_configuration_mismatch(self):
        database = Mock()
        mismatched_queue = {
            "active_requests": 0,
            "waiting_requests": 0,
            "queued_bytes": 0,
            **self.api.expected_granite_queue_limits(),
            "max_per_owner": 3,
        }
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {
                "supports_streaming": False,
                "supports_image_input": False,
                "generation": self.api.generation_policy_capabilities(),
            },
            "timeouts": granite_timeout_payload(self.api),
            "queue": mismatched_queue,
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["dependencies"]["granite"])
        self.assertFalse(response.get_json()["queue_configuration_matches"])
        self.assertEqual(response.get_json()["queue"], mismatched_queue)

    def test_readiness_rejects_generation_policy_mismatch(self):
        database = Mock()
        mismatched_policy = self.api.generation_policy_capabilities()
        mismatched_policy["max_output_tokens"] -= 1
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {
                "supports_streaming": False,
                "supports_image_input": False,
                "generation": mismatched_policy,
            },
            "timeouts": granite_timeout_payload(self.api),
            "queue": granite_queue_payload(self.api),
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            response = self.client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["dependencies"]["granite"])
        self.assertEqual(response.get_json()["generation"], {
            "configuration_matches": False,
            "rocky": self.api.generation_policy_capabilities(),
            "granite": mismatched_policy,
        })

    def test_readiness_requires_exact_image_limit_parity(self):
        database = Mock()
        mismatched_limits = self.api.image_limit_capabilities()
        mismatched_limits["max_total_pixels"] -= 1
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "ok": True,
            "model": self.api.INFERENCE_MODEL,
            "capabilities": {
                "supports_streaming": False,
                "supports_image_input": True,
                "generation": self.api.generation_policy_capabilities(),
                "image_limits": mismatched_limits,
            },
            "timeouts": granite_timeout_payload(self.api),
            "queue": granite_queue_payload(self.api),
        }
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            mismatch = self.client.get("/ready")

        self.assertEqual(mismatch.status_code, 503)
        self.assertFalse(mismatch.get_json()["image_input"]["limits_match"])
        self.assertEqual(
            mismatch.get_json()["image_input"]["granite_limits"],
            mismatched_limits,
        )

        granite_response.json.return_value["capabilities"][
            "image_limits"
        ] = self.api.image_limit_capabilities()
        with (
            patch.object(self.api, "api_keys_col", database),
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api.requests, "get", return_value=granite_response),
        ):
            matched = self.client.get("/ready")

        self.assertEqual(matched.status_code, 200)
        self.assertTrue(matched.get_json()["image_input"]["limits_match"])

    def test_service_key_cannot_call_responses_without_trusted_proxy_context(self):
        service_key = {
            "key_id": "service-key-one",
            "owner_id": "rocky-chat-service@kent.edu",
            "owner_type": "service",
            "key_scope": "service",
            "is_active": True,
        }
        with (
            patch.object(self.api, "get_key_doc", return_value=service_key),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Attempt a direct service-key call.",
                    "store": False,
                },
                headers={"Authorization": "Bearer service-key"},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "invalid_proxy_authentication",
        )
        request_ai.assert_not_called()

    def test_service_key_can_call_responses_through_trusted_proxy(self):
        service_key = {
            "key_id": "service-key-one",
            "owner_id": "rocky-chat-service@kent.edu",
            "owner_type": "service",
            "key_scope": "service",
            "is_active": True,
        }
        with (
            patch.object(self.api, "get_key_doc", return_value=service_key),
            patch.object(
                self.api,
                "INTERNAL_PROXY_SECRET",
                "synthetic-internal-proxy-secret",
            ),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Trusted reply",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "A trusted proxy request.",
                    "store": False,
                },
                headers={
                    "Authorization": "Bearer service-key",
                    "X-Rocky-Internal-Secret": "synthetic-internal-proxy-secret",
                    "X-Rocky-User-Id": "student-one",
                },
            )

        self.assertEqual(response.status_code, 200)
        request_ai.assert_called_once()

    def test_context_budget_drops_oldest_complete_turns(self):
        history = [
            {"role": "user", "content": "oldest-1234"},
            {"role": "assistant", "content": "newest-1234"},
        ]
        current = [{"role": "user", "content": "current"}]
        with patch.object(self.api, "MAX_CONTEXT_CHARS", 20):
            retained, omitted = self.api.bounded_history_messages(history, current)

        self.assertEqual(retained, [])
        self.assertEqual(omitted, 2)

    def test_chat_api_authenticates_requests_to_granite(self):
        granite_response = Mock(status_code=200)
        granite_response.json.return_value = {
            "model": self.api.INFERENCE_MODEL,
            "output_text": "Authenticated reply",
            "metadata": {},
            "telemetry": {},
        }
        with (
            patch.object(self.api, "GRANITE_AUTH_TOKEN", "synthetic-granite-token"),
            patch.object(self.api.requests, "post", return_value=granite_response) as post,
        ):
            result = self.api.request_ai({
                "model": self.api.PUBLIC_MODEL,
                "input": "Hello",
            })

        self.assertEqual(result["output_text"], "Authenticated reply")
        self.assertEqual(
            post.call_args.kwargs["headers"]["X-Rocky-Granite-Token"],
            "synthetic-granite-token",
        )

    def test_buffered_non_busy_granite_503_remains_a_network_failure(self):
        granite_response = Mock(status_code=503)
        granite_response.json.return_value = {
            "error": {
                "type": "service_unavailable",
                "message": "Private Granite configuration detail.",
            }
        }
        with patch.object(
            self.api.requests,
            "post",
            return_value=granite_response,
        ):
            result = self.api.request_ai({
                "model": self.api.PUBLIC_MODEL,
                "input": "Hello",
            })

        self.assertEqual(result["error_type"], "network")
        self.assertEqual(result["error"], "Model service request failed.")
        self.assertNotIn("Private Granite", result["error"])

    def test_streaming_client_authenticates_and_targets_inference_model(self):
        granite_stream = Mock(spec=self.api.GraniteEventStream)
        with (
            patch.object(self.api, "GRANITE_AUTH_TOKEN", "synthetic-granite-token"),
            patch.object(
                self.api,
                "open_granite_stream",
                return_value=granite_stream,
            ) as open_stream,
        ):
            result = self.api.request_ai_stream({
                "model": self.api.PUBLIC_MODEL,
                "input": "Hello",
            })

        self.assertIs(result, granite_stream)
        self.assertEqual(open_stream.call_args.args[0], self.api.GRANITE_URL)
        self.assertEqual(
            open_stream.call_args.args[2],
            {"X-Rocky-Granite-Token": "synthetic-granite-token"},
        )
        self.assertEqual(
            open_stream.call_args.args[4],
            self.api.INFERENCE_MODEL,
        )

    def test_streaming_web_history_marks_user_sent_and_saves_assistant(self):
        granite_stream, _upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Web answer"},
                {
                    "type": "completed",
                    "telemetry": {},
                    "metadata": {},
                },
            ],
        )
        chat_context = {
            "user_id": "student-one",
            "user_email": "student@kent.edu",
            "user_name": "Student One",
        }
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(self.api, "should_use_web_history", return_value=True),
            patch.object(
                self.api,
                "get_chat_user_context",
                return_value=chat_context,
            ),
            patch.object(
                self.api,
                "get_or_create_conversation",
                return_value="conversation-one",
            ),
            patch.object(self.api, "load_recent_messages", return_value=[]),
            patch.object(
                self.api,
                "save_message",
                side_effect=["user-message-one", "assistant-message-one"],
            ) as save_message,
            patch.object(self.api, "update_message_status") as update_status,
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ),
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ),
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Web question",
                    "stream": True,
                },
                headers={"Authorization": "Bearer valid-key"},
                buffered=True,
            )

        events = decode_sse_events(response)
        self.assertEqual(
            events[-1]["response"]["conversation_id"],
            "conversation-one",
        )
        self.assertEqual(
            response.headers["X-Rocky-Conversation-Id"],
            "conversation-one",
        )
        self.assertEqual(response.headers["X-Rocky-Message-Stored"], "true")
        update_status.assert_called_once_with(
            "conversation-one",
            "student-one",
            "user-message-one",
            "sent",
        )
        self.assertEqual(save_message.call_count, 2)
        assistant_call = save_message.call_args_list[1]
        self.assertEqual(assistant_call.kwargs["role"], "assistant")
        self.assertEqual(assistant_call.kwargs["content"], "Web answer")

    def test_image_input_is_rejected_while_public_rollout_flag_is_disabled(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        request_body["model"] = self.api.PUBLIC_MODEL
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", False),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["param"],
            "input[0].content[1].type",
        )
        request_ai.assert_not_called()

    def test_image_input_is_verified_normalized_and_sent_to_granite(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        request_body["model"] = self.api.PUBLIC_MODEL
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "A single pixel.",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
            patch.object(self.api, "enrich_telemetry_interaction") as enrich,
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        model_request = request_ai.call_args.args[0]
        image = model_request["input"][0]["content"][1]
        self.assertEqual(image["type"], "input_image")
        self.assertEqual(image["mime_type"], "image/png")
        self.assertEqual((image["width"], image["height"]), (1, 1))
        self.assertNotIn("image_url", image)
        self.assertEqual(
            model_request["max_output_tokens"],
            self.api.MAX_IMAGE_OUTPUT_TOKENS,
        )
        model_input_record = enrich.call_args_list[-1].args[1]["request"]
        self.assertEqual(len(model_input_record["image_inputs"]), 1)
        self.assertEqual(
            model_input_record["model_input"]["input"][0]["content"][1][
                "image_base64"
            ],
            "[OMITTED: stored image payload]",
        )
        self.assertIn("data:image/png;base64,", str(model_input_record["body"]))

    def test_image_requests_accept_the_larger_output_token_limit(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        request_body["model"] = self.api.PUBLIC_MODEL
        request_body["max_output_tokens"] = self.api.MAX_IMAGE_OUTPUT_TOKENS
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "A single pixel.",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            request_ai.call_args.args[0]["max_output_tokens"],
            self.api.MAX_IMAGE_OUTPUT_TOKENS,
        )

    def test_text_requests_reject_the_image_only_output_token_range(self):
        with (
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json={
                    "model": self.api.PUBLIC_MODEL,
                    "input": "Hello",
                    "max_output_tokens": self.api.MAX_OUTPUT_TOKENS + 1,
                },
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["param"], "max_output_tokens")
        request_ai.assert_not_called()

    def test_interleaved_image_content_preserves_public_block_order(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        image = request_body["input"][0]["content"][1]
        request_body["model"] = self.api.PUBLIC_MODEL
        request_body["store"] = False
        request_body["input"][0]["content"] = [
            {"type": "input_text", "text": "Before."},
            image,
            {"type": "input_text", "text": "Between."},
            dict(image),
            {"type": "input_text", "text": "After."},
        ]
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Ordered answer.",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        normalized_content = request_ai.call_args.args[0]["input"][0]["content"]
        self.assertEqual(
            [block["type"] for block in normalized_content],
            ["input_text", "input_image", "input_text", "input_image", "input_text"],
        )
        self.assertEqual(
            [block["text"] for block in normalized_content if block["type"] == "input_text"],
            ["Before.", "Between.", "After."],
        )

    def test_enabled_image_input_rejects_remote_sources_before_generation(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        request_body["model"] = self.api.PUBLIC_MODEL
        request_body["input"][0]["content"][1]["image_url"] = (
            "https://example.test/student-image.png"
        )
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(self.api, "request_ai") as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"],
            {
                "message": (
                    "image_url must be a base64 data URL containing a JPEG, PNG, "
                    "or WebP image."
                ),
                "type": "invalid_request_error",
                "param": "input[0].content[1].image_url",
                "code": "unsupported_image_source",
            },
        )
        request_ai.assert_not_called()

    def test_verified_image_input_can_use_the_public_streaming_path(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        request_body["model"] = self.api.PUBLIC_MODEL
        request_body["stream"] = True
        granite_stream, upstream_response = make_granite_event_stream(
            self.api,
            [
                {"type": "delta", "text": "Image answer"},
                {"type": "completed", "telemetry": {}, "metadata": {}},
            ],
        )
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ) as request_stream,
            patch.object(
                self.api,
                "finish_telemetry_interaction",
                return_value=True,
            ),
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
                buffered=True,
            )

        events = decode_sse_events(response)
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output_text"], "Image answer")
        internal_image = request_stream.call_args.args[0]["input"][0]["content"][1]
        self.assertEqual(internal_image["type"], "input_image")
        upstream_response.close.assert_called_once()

    def test_verified_image_can_be_the_only_user_content(self):
        request_body = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        request_body["model"] = self.api.PUBLIC_MODEL
        request_body["input"][0]["content"] = [
            request_body["input"][0]["content"][1]
        ]
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(self.api, "get_key_doc", return_value={"owner_id": "user"}),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Image-only answer",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            response = self.client.post(
                "/v1/responses",
                json=request_body,
                headers={"Authorization": "Bearer valid-key"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            request_ai.call_args.args[0]["input"][0]["content"][0]["type"],
            "input_image",
        )

    def test_owned_history_converts_private_images_to_safe_public_blocks(self):
        internal_image = {
            "type": "input_image",
            "mime_type": "image/png",
            "image_base64": "QUJDRA==",
            "detail": "auto",
            "byte_length": 4,
            "width": 1,
            "height": 1,
            "sha256": "0" * 64,
        }

        exported = self.api.clean_message_for_export({
            "message_id": "message-image",
            "role": "user",
            "content": "Inspect this",
            "input_images": [
                internal_image,
                {**internal_image, "mime_type": "image/svg+xml"},
                {**internal_image, "byte_length": 99},
            ],
        })

        self.assertEqual(
            exported["input_images"],
            [{
                "type": "input_image",
                "image_url": "data:image/png;base64,QUJDRA==",
                "detail": "auto",
            }],
        )
        self.assertNotIn("image_base64", str(exported))
        markdown = self.api.format_conversation_markdown(
            {"title": "Image chat"},
            [{"role": "user", "content": "Inspect this", "input_images": [internal_image]}],
        )
        self.assertIn("1 attached image(s)", markdown)

    def test_post_rocky_api_is_not_registered(self):
        response = self.client.post("/rocky-api", json={})

        self.assertEqual(response.status_code, 404)

    def test_conversation_routes_remain_independently_registered(self):
        rules = {
            (rule.rule, method)
            for rule in self.api.app.url_map.iter_rules()
            for method in rule.methods
        }

        self.assertIn(("/conversations/list", "POST"), rules)
        self.assertIn(("/conversations/<conversation_id>", "POST"), rules)
        self.assertIn(("/conversations/<conversation_id>/export", "POST"), rules)


if __name__ == "__main__":
    unittest.main()
