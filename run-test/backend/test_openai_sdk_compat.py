from __future__ import annotations

import importlib.util
import json
import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from mongita import MongitaClientMemory
from openai import AuthenticationError, OpenAI


ROOT = Path(__file__).resolve().parents[2]
API_ROCKY_DIR = ROOT / "api-rocky"
MODULE_PATH = API_ROCKY_DIR / "api.py"
IMAGE_INPUT_FIXTURE = ROOT / "run-test" / "fixtures" / "responses_image_input.json"
ROOM_DEMO = ROOT / "rocky-interface" / "static" / "examples" / "room_lookup.py"


def load_test_api():
    spec = importlib.util.spec_from_file_location("api_rocky_openai_compat", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load api-rocky for OpenAI SDK compatibility tests.")

    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(API_ROCKY_DIR))
    try:
        with patch.dict(os.environ, {
            "OLLAMA_MODEL": "gemma4:latest",
            "ROCKY_APP_ENV": "test",
            "ROCKY_CHAT_API_KEY": "",
            "ROCKY_TELEMETRY_ENABLED": "false",
            "ROCKY_TEST_SKIP_DATABASE_INIT": "true",
        }):
            spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(API_ROCKY_DIR))
    return module


class OpenAiSdkCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = load_test_api()
        cls.api.app.config["TESTING"] = True
        cls.flask_client = cls.api.app.test_client()

    def sdk_client(self, api_key="valid-key"):
        def forward(request: httpx.Request) -> httpx.Response:
            response = self.flask_client.open(
                path=request.url.raw_path.decode("utf-8"),
                method=request.method,
                headers=dict(request.headers),
                data=request.content,
            )
            return httpx.Response(
                status_code=response.status_code,
                headers=dict(response.headers),
                content=response.data,
                request=request,
            )

        http_client = httpx.Client(transport=httpx.MockTransport(forward))
        return OpenAI(
            api_key=api_key,
            base_url="http://rocky.test/v1",
            http_client=http_client,
            max_retries=0,
        )

    def granite_stream(self, *deltas: str, metadata=None, tool_calls=None):
        upstream_response = Mock()
        events = [
            {"type": "started", "model": self.api.INFERENCE_MODEL},
            *({"type": "delta", "text": delta} for delta in deltas),
        ]
        events.append(
            {
                "type": "completed",
                **({"tool_calls": tool_calls} if tool_calls is not None else {}),
                "telemetry": {
                    "provider": {
                        "prompt_eval_count": 2,
                        "eval_count": 2,
                        "stop_reason": "stop",
                    },
                },
                "metadata": metadata or {},
            }
        )
        return self.api.GraniteEventStream(
            upstream_response,
            iter([
                b"\n",
                *(
                    json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"
                    for event in events
                ),
            ]),
            [0],
            self.api.INFERENCE_MODEL,
        )

    def test_models_list_parses_with_official_sdk(self):
        with patch.object(self.api, "get_key_doc", return_value={"key_id": "key-one"}):
            with self.sdk_client() as client:
                models = client.models.list()

        self.assertEqual(len(models.data), 1)
        self.assertEqual(models.data[0].id, self.api.PUBLIC_MODEL)
        self.assertEqual(models.data[0].object, "model")
        self.assertEqual(models.data[0].owned_by, "kent-state")

    def test_downloadable_room_demo_through_sdk_and_public_routes(self):
        example = runpy.run_path(str(ROOM_DEMO))
        api = self.api
        calls = [{"function": {"name": "lookup_room", "arguments": {"course": "DEMO-101"}}}]

        def bridge(body, **kwargs):
            effort = body["reasoning"]["effort"]
            meta = {"requested_effort": effort, "effective_effort": effort, "thinking_present": False}
            if body.get("tools"):
                return {"output_text": preamble, "tool_calls": calls, "metadata": meta}
            return {"output_text": body["input"][-1]["output"], "metadata": meta}

        def streaming_bridge(body, **kwargs):
            reply = bridge(body)
            return self.granite_stream(*([reply["output_text"]] if reply["output_text"] else []),
                                      metadata=reply["metadata"], tool_calls=reply.get("tool_calls"))

        with (patch.object(api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
              patch.object(api, "ENABLE_STREAMING", True),
              patch.object(api, "get_key_doc", return_value={"key_id": "demo"}),
              patch.object(api, "fetch_granite_readiness", side_effect=lambda: (
                  200, {"model": api.INFERENCE_MODEL, "capabilities": {
                      "generation": api.generation_policy_capabilities(), "supports_streaming": True,
                      "supports_image_input": api.ENABLE_IMAGE_INPUT, "image_limits": api.image_limit_capabilities(),
                  }}
              )),
              patch.object(api, "responses_col", MongitaClientMemory().db.responses),
              patch.object(api, "request_ai", side_effect=bridge),
              patch.object(api, "request_ai_stream", side_effect=streaming_bridge),
              self.sdk_client() as client):
            for stream in (False, True):
                for stateless in (False, True):
                    for preamble in ("", "Checking the room."):
                        with self.subTest(stream=stream, stateless=stateless, preamble=preamble):
                            answer = example["run_demo"](client, stream=stream, stateless=stateless)
                            self.assertRegex(answer, r"^MAPLE-[A-F0-9]{8}$")

    def test_room_demo_never_dispatches_an_unfinished_stream(self):
        from contextlib import nullcontext

        example = runpy.run_path(str(ROOM_DEMO))
        for terminal in (None, "response.incomplete", "response.failed", "error"):
            with self.subTest(terminal=terminal):
                client = Mock()
                client.models.list.return_value.data = [Mock(metadata={
                    "supports_streaming_function_calls": True, "supports_function_call_outputs": True,
                    "supported_reasoning_efforts": ["low"],
                })]
                events = [Mock(type="response.output_item.done")]
                if terminal:
                    events.append(Mock(type=terminal))
                client.responses.create.return_value = nullcontext(events)
                with self.assertRaises(ValueError):
                    example["run_demo"](client, stream=True)
                self.assertEqual(client.responses.create.call_count, 1)

    def test_response_create_exposes_output_text(self):
        with (
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Compatible response",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ),
        ):
            with self.sdk_client() as client:
                response = client.responses.create(
                    model=self.api.PUBLIC_MODEL,
                    input="Compatibility check",
                    store=False,
                )

        self.assertEqual(response.status, "completed")
        self.assertEqual(response.output_text, "Compatible response")

    def test_sdk_reasoning_option_reaches_buffered_and_streaming_requests(self):
        with (
            patch.object(self.api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
            patch.object(self.api, "get_key_doc", return_value={"key_id": "test-key"}),
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api, "request_ai", return_value={"output_text": "BLUE"}) as buffered,
            patch.object(self.api, "request_ai_stream", return_value=self.granite_stream("BLUE", metadata={
                "requested_effort": "xhigh", "effective_effort": "xhigh", "thinking_present": False,
            })) as streaming,
            self.sdk_client() as client,
        ):
            response = client.responses.create(model=self.api.PUBLIC_MODEL, input="Color?",
                                               reasoning={"effort": "low"}, store=False)
            self.assertEqual(response.reasoning.effort, "low")
            self.assertEqual(buffered.call_args.args[0]["reasoning"], {"effort": "low"})
            with client.responses.create(model=self.api.PUBLIC_MODEL, input="Color?", stream=True,
                                         reasoning={"effort": "xhigh"}, store=False) as stream:
                events = list(stream)
            self.assertEqual(events[-1].type, "response.completed")
            self.assertEqual(events[-1].response.reasoning.effort, "xhigh")
            self.assertEqual(streaming.call_args.args[0]["reasoning"], {"effort": "xhigh"})

    def test_response_stream_iterates_with_official_sdk(self):
        granite_stream = self.granite_stream("Compatible ", "stream")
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
        ):
            with self.sdk_client() as client:
                stream = client.responses.create(
                    model=self.api.PUBLIC_MODEL,
                    input="Compatibility check",
                    store=False,
                    stream=True,
                    parallel_tool_calls=True,
                )
                received = list(stream)

        self.assertEqual(received[0].type, "response.created")
        self.assertEqual(received[-1].type, "response.completed")
        self.assertEqual(received[-1].response.output_text, "Compatible stream")
        for event in (received[0], received[1], received[-1]):
            self.assertIs(event.response.parallel_tool_calls, True)
            self.assertEqual((event.response.tool_choice, event.response.tools), ("none", []))

    def test_stateless_replay_accepts_sdk_model_dump(self):
        from openai import BadRequestError
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        with (
            patch.object(self.api, "INFERENCE_MODEL", "qwen4:35b-a3b-q4_K_M"),
            patch.object(self.api, "get_key_doc", return_value={"key_id": "test-key"}),
            patch.object(self.api, "request_ai", side_effect=[
                {"output_text": "", "tool_calls": [{"function": {"name": "lookup", "arguments": {}}}]},
                {"output_text": "Room 12"},
            ]) as dispatch,
            self.sdk_client() as client,
        ):
            user = {"role": "user", "content": "Which room?"}
            opts = {"model": self.api.PUBLIC_MODEL, "store": False}
            first = client.responses.create(input=[user], tools=[tool], **opts)
            call = first.output[0].model_dump()
            output = {"type": "function_call_output", "call_id": call["call_id"], "output": "Room 12"}
            for extra in ({"caller": {"type": "direct"}}, {"namespace": "hosted"}, {"unknown": None}):
                with self.assertRaises(BadRequestError):
                    client.responses.create(input=[user, {**call, **extra}, output], **opts)
            final = client.responses.create(input=[user, call, output], **opts)
            self.assertEqual(final.output_text, "Room 12")
            self.assertEqual(dispatch.call_count, 2)

    def test_response_image_input_can_stream_through_official_sdk(self):
        payload = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        content = payload["input"][0]["content"]
        granite_stream = self.granite_stream("Compatible image ", "stream")
        with (
            patch.object(self.api, "ENABLE_STREAMING", True),
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai_stream",
                return_value=granite_stream,
            ) as request_ai_stream,
        ):
            with self.sdk_client() as client:
                stream = client.responses.create(
                    model=self.api.PUBLIC_MODEL,
                    input=[{"role": "user", "content": content}],
                    store=False,
                    stream=True,
                )
                received = list(stream)

        self.assertEqual(received[-1].type, "response.completed")
        self.assertEqual(received[-1].response.output_text, "Compatible image stream")
        internal_image = request_ai_stream.call_args.args[0]["input"][0]["content"][1]
        self.assertEqual(internal_image["type"], "input_image")
        self.assertEqual(internal_image["mime_type"], "image/png")
        self.assertNotIn("image_url", internal_image)

    def test_response_image_input_is_accepted_from_official_sdk(self):
        payload = json.loads(IMAGE_INPUT_FIXTURE.read_text(encoding="utf-8"))
        content = payload["input"][0]["content"]
        with (
            patch.object(self.api, "ENABLE_IMAGE_INPUT", True),
            patch.object(
                self.api,
                "get_key_doc",
                return_value={"key_id": "key-one", "owner_id": "student-one"},
            ),
            patch.object(
                self.api,
                "request_ai",
                return_value={
                    "output_text": "Compatible image response",
                    "model": self.api.INFERENCE_MODEL,
                    "metadata": {},
                },
            ) as request_ai,
        ):
            with self.sdk_client() as client:
                response = client.responses.create(
                    model=self.api.PUBLIC_MODEL,
                    input=[{"role": "user", "content": content}],
                    store=False,
                )

        self.assertEqual(response.output_text, "Compatible image response")
        internal_image = request_ai.call_args.args[0]["input"][0]["content"][1]
        self.assertEqual(internal_image["type"], "input_image")
        self.assertEqual(internal_image["mime_type"], "image/png")
        self.assertNotIn("image_url", internal_image)

    def test_authentication_error_parses_with_official_sdk(self):
        with patch.object(self.api, "get_key_doc", return_value=None):
            with self.assertRaises(AuthenticationError) as raised:
                with self.sdk_client(api_key="invalid-key") as client:
                    client.models.list()

        self.assertEqual(raised.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
