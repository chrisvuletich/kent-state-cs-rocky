"""Phase 0: offline evidence and target shapes, not live Rocky route tests."""

import json
import unittest
from pathlib import Path

from openai.types.responses import Response, ResponseStreamEvent
from pydantic import TypeAdapter


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "qwen4"


class Qwen4ContractFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        records = [json.loads(line) for line in (FIXTURES / "ollama-granite.jsonl").read_text().splitlines()]
        cls.environment = records[0]["metadata"]
        cls.cases = {}
        for record in records[1:]:
            cls.cases.setdefault(record["case"], []).append(record)
        cls.target = json.loads((FIXTURES / "target-round-trip.json").read_text())

    def exchange(self, case):
        request, *records = self.cases[case]
        payload = request["request"]
        self.assertEqual(payload["model"], self.environment["model"])
        frames = [r["chunk" if payload["stream"] else "response"] for r in records]
        self.assertTrue(frames)
        self.assertEqual([frame["done"] for frame in frames], [False] * (len(frames) - 1) + [True])
        for frame in frames:
            self.assertEqual(frame["model"], payload["model"])
            self.assertIn(frame["message"].get("thinking"), (None, "", "[redacted]"))
        return payload, frames

    def test_native_reasoning_and_token_limit(self):
        self.assertEqual(self.environment["ollama_version"], "0.40.21")
        self.assertRegex(self.environment["digest"], r"^[a-f0-9]{64}$")
        self.assertTrue({"tools", "thinking"} <= set(self.environment["capabilities"]))
        for case in ("omitted", "high", "xhigh"):
            with self.subTest(case=case):
                request, (frame,) = self.exchange("text-" + case)
                if case == "omitted":
                    self.assertNotIn("think", request)
                else:
                    self.assertEqual(request["think"], case)
                self.assertEqual(frame["message"]["content"], "BLUE")
                self.assertEqual(frame["done_reason"], "stop")
        request, (frame,) = self.exchange("length")
        self.assertEqual(request["options"]["num_predict"], 1)
        self.assertEqual((frame["done_reason"], frame["eval_count"], frame["message"]["content"]),
                         ("length", 1, ""))

    def test_native_calls_and_results_without_replaying_thinking(self):
        for transport in ("buffered", "stream"):
            for mode, think in (("off", False), ("low", "low")):
                case = f"{transport}-{mode}"
                with self.subTest(case=case):
                    request, frames = self.exchange(case + "-call")
                    followup, result = self.exchange(case + "-result")
                    self.assertEqual(request["think"], think)
                    self.assertEqual(followup["think"], think)
                    self.assertEqual(request["stream"], transport == "stream")
                    self.assertEqual(followup["stream"], request["stream"])
                    self.assertEqual(request["tools"], followup["tools"])
                    self.assertEqual(request["tools"][0]["function"]["name"], "lookup_room")
                    self.assertTrue(all(not frame["message"]["content"] for frame in frames))
                    call_frames = [f for f in frames if f["message"].get("tool_calls")]
                    self.assertEqual(len(call_frames), 1)
                    self.assertEqual(call_frames[0]["done"], transport == "buffered")
                    call, = call_frames[0]["message"]["tool_calls"]
                    self.assertTrue(call["id"])
                    self.assertEqual(call["function"]["arguments"], {"course": "DEMO-101"})
                    self.assertEqual(call["function"]["name"], "lookup_room")
                    user, assistant, tool = followup["messages"]
                    self.assertEqual([user], request["messages"])
                    self.assertEqual(assistant, {"role": "assistant", "content": "", "tool_calls": [call]})
                    self.assertEqual(tool, {"role": "tool", "tool_name": "lookup_room",
                                            "tool_call_id": call["id"], "content": "MAPLE-731"})
                    for part in (frames, result):
                        self.assertEqual(any(f["message"].get("thinking") for f in part), mode == "low")
                        self.assertEqual(part[-1]["done_reason"], "stop")
                    self.assertFalse(any(f["message"].get("tool_calls") for f in result))
                    self.assertEqual("".join(f["message"]["content"] for f in result), tool["content"])

    def test_designed_public_fixture_matches_both_continuation_forms(self):
        response = self.target["buffered_response"]
        Response.model_validate(response)
        call, = response["output"]
        first = self.target["first_request"]
        self.assertEqual(call["type"], "function_call")
        self.assertEqual(call["name"], first["tools"][0]["name"])
        self.assertEqual(json.loads(call["arguments"]), {"course": "DEMO-101"})
        self.assertNotEqual(call["id"], call["call_id"])
        stored = self.target["stored_followup"]
        self.assertEqual(stored["previous_response_id"], response["id"])
        output, = stored["input"]
        self.assertEqual(output, {"type": "function_call_output", "call_id": call["call_id"], "output": "MAPLE-731"})
        stateless = self.target["stateless_followup"]
        self.assertIs(stateless["store"], False)
        self.assertEqual(stateless["input"], [{"role": "user", "content": first["input"]}, call, output])

    def test_designed_public_stream_reconstructs_buffered_output(self):
        adapter = TypeAdapter(ResponseStreamEvent)
        events = []
        for block in (FIXTURES / "target-tool-stream.sse").read_text().strip().split("\n\n"):
            kind, data = block.splitlines()
            self.assertTrue(data.startswith("data: "))
            event = json.loads(data.removeprefix("data: "))
            adapter.validate_python(event)
            self.assertEqual(kind, "event: " + event["type"])
            self.assertEqual(event["sequence_number"], len(events))
            events.append(event)
        self.assertEqual([e["type"] for e in events], [
            "response.created", "response.in_progress", "response.output_item.added",
            "response.function_call_arguments.delta", "response.function_call_arguments.done",
            "response.output_item.done", "response.completed",
        ])
        buffered = self.target["buffered_response"]
        call, = buffered["output"]
        self.assertEqual(events[-1]["response"], buffered)
        self.assertEqual(events[5]["item"], call)
        for e in events[2:6]:
            self.assertEqual(e["output_index"], 0)
            self.assertEqual(e["item"]["id"] if "item" in e else e["item_id"], call["id"])
        self.assertEqual(events[2]["item"]["call_id"], call["call_id"])
        self.assertEqual(events[3]["delta"], events[4]["arguments"])
        self.assertEqual(events[4]["arguments"], call["arguments"])
