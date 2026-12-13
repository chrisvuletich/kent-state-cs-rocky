"""Regression checks for the Responses API and website conversation history."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

from bson import BSON
from mongita import MongitaClientMemory

from rocky_common.reasoning import QWEN4_MODEL
from test_api_rocky_route_contract import (
    IMAGE_INPUT_FIXTURE, decode_sse_events, load_api_with_test_initialization_seam,
    make_granite_event_stream,
)
from test_api_rocky_telemetry import Current


class ResponseBaseline(unittest.TestCase):
    def setUp(self):
        api = self.api = load_api_with_test_initialization_seam({
            "OLLAMA_MODEL": QWEN4_MODEL, "ROCKY_ENABLE_STREAMING": "true",
            "ROCKY_REQUIRE_REQUEST_LOGGING": "true", "ROCKY_MAX_REQUEST_BYTES": "10485760",
            "ROCKY_ENABLE_IMAGE_INPUT": "true",
        })
        self.db = db = MongitaClientMemory()["synthetic"]
        self.current = Current()
        api.telemetry_store = api.TelemetryStore(db.interactions, self.current)
        self.get_key_doc = api.get_key_doc
        api.get_key_doc = Mock(return_value={"owner_id": "u", "key_id": "test", "is_active": True})
        api.request_ai = Mock(return_value={"output_text": "reply", "model": QWEN4_MODEL, "metadata": {}})
        api.responses_col = db.responses
        api.app.config.update(PROPAGATE_EXCEPTIONS=False)

    def post(self, **fields):
        with self.api.app.test_client() as client:
            return client.post("/v1/responses", json={
                "model": self.api.PUBLIC_MODEL, "input": "hi", "store": False, **fields})

    def assert_terminal_error(self, result, status, code, stage):
        self.assertEqual(result.status_code, status)
        self.assertTrue(result.is_json)
        error = result.json["error"]
        self.assertEqual(set(error), {"message", "type", "code", "param"})
        self.assertEqual(error["code"], code)
        if status >= 500:
            self.assertEqual(error["type"], "server_error")
        request_id = result.headers["x-request-id"]
        self.assertEqual(result.headers["X-Rocky-Request-Id"], request_id)
        row = self.db.interactions.find_one({"_id": request_id})
        self.assertEqual(row["state"], "terminal")
        self.assertEqual(row["outcome"], "failed" if status >= 500 else "rejected")
        self.assertEqual((row["http_status"], row["error_stage"]), (status, stage))
        self.assertEqual(row["response"]["body"], result.json)
        self.assertNotIn("synthetic database detail", str(row))
        self.assertEqual(self.current.document["active_requests"], 0)
        self.assertEqual(self.db.interactions.count_documents({"state": "received"}), 0)

    def enable_limits(self):
        self.api.rate_limiter = Mock()
        self.api.rate_limiter.consume.return_value = self.api.RateLimitDecision(True, 10, 9, 30)

    def test_bad_content_type(self):
        self.enable_limits()
        for role in ("user", "assistant"):
            for value in ([], {}, None, True, 1):
                with self.subTest(value=value, role=role):
                    result = self.post(input=[{"role": role, "content": [{"type": value}]}])
                    self.assert_terminal_error(result, 400, "invalid_type", "validation")
                    self.assertEqual(result.json["error"]["param"], "input[0].content[0].type")
                    self.assertEqual(result.headers["x-ratelimit-remaining-requests"], "9")
        self.assertEqual(self.api.rate_limiter.consume.call_count, 10)
        self.api.request_ai.assert_not_called()

    def test_unsupported_json_uses_the_malformed_body_path(self):
        self.enable_limits()
        for value in (b'{"bad\\u0000key":1}', b'"\\ud800"', b'1e999', b'9223372036854775808',
                      b'[' * 70 + b'0' + b']' * 70, b'[' * 1200 + b'0' + b']' * 1200):
            body = b'{"input":"hi","metadata":' + value + b'}'
            with self.api.app.test_client() as client:
                result = client.post("/v1/responses", data=body, content_type="application/json")
            self.assert_terminal_error(result, 400, "invalid_json", "body")
            row = self.db.interactions.find_one({"_id": result.headers["x-request-id"]})
            self.assertIsNone(row["request"]["body"])
            self.assertEqual(row["request"]["malformed_body"]["byte_length"], len(body))
            self.assertEqual(result.headers["x-ratelimit-remaining-requests"], "9")
        self.api.request_ai.assert_not_called()

    def test_rejected_objects_do_not_leak_into_summaries_or_errors(self):
        secret = {"api_key": "synthetic-secret"}
        for fields in ({"model": secret}, {"conversation_id": secret}, {"previous_response_id": secret},
                       {"input": [{"role": secret, "content": "hi"}]}):
            with self.subTest(fields=fields):
                result = self.post(**fields)
                self.assertEqual(result.status_code, 400)
                row = self.db.interactions.find_one({"_id": result.headers["x-request-id"]})
                self.assertNotIn("synthetic-secret", str(row))
                self.assertNotIn("synthetic-secret", str(result.json))
        self.api.request_ai.assert_not_called()

    def test_nested_tool_json_cannot_break_bson_encoding(self):
        # The outer request is valid Unicode but decoding the embedded string
        # produces a lone surrogate. Test the real encoder even under Mongita.
        embedded = json.dumps({"value": chr(0xd800)})
        for kind, key in (("function_call", "arguments"), ("function_call_output", "output")):
            item = {"type": kind, "call_id": "test", key: embedded}
            result = self.post(input=[item])
            self.assertEqual(result.status_code, 400)
            row = self.db.interactions.find_one({"_id": result.headers["x-request-id"]})
            self.assertEqual(row["request"]["body"]["input"][0][key], "[REDACTED]")
            BSON.encode(row["request"])
        self.api.request_ai.assert_not_called()

    def test_key_store_unavailable(self):
        self.enable_limits()
        self.api.get_key_doc.side_effect = RuntimeError("synthetic database detail")
        with self.assertLogs(self.api.app.logger, level="WARNING") as logs:
            with self.api.app.test_client() as client:
                models = client.get("/v1/models")
                normal = self.post()
                private = client.post("/conversations/list", json={})
                self.api.app.config["MAX_CONTENT_LENGTH"] = 8
                oversized = self.post()
        for result in (models, normal, oversized):
            self.assert_terminal_error(result, 503, "authentication_unavailable", "authentication")
        self.assertEqual(private.status_code, 503)
        self.assertIsInstance(private.json["error"], str)
        self.assertNotIn("synthetic database detail", str(logs.output))
        self.assertEqual(self.db.interactions.count_documents({}), 3)
        self.api.rate_limiter.consume.assert_not_called()
        self.api.request_ai.assert_not_called()

    def test_context_store_unavailable(self):
        self.enable_limits()
        self.api.load_response_context = Mock(side_effect=RuntimeError("synthetic database detail"))
        with patch.object(self.api, "request_ai_stream") as stream:
            for streaming in (True, False):
                result = self.post(previous_response_id="resp_test", stream=streaming)
                self.assert_terminal_error(result, 503, "response_storage_unavailable", "conversation")
                self.assertEqual(result.headers["x-ratelimit-remaining-requests"], "9")
            stream.assert_not_called()
        self.api.request_ai.assert_not_called()

    def test_missing_records_are_distinct_from_missing_collections(self):
        self.api.get_key_doc.return_value = None
        self.assert_terminal_error(self.post(), 401, "invalid_api_key", "authentication")
        self.api.get_key_doc.return_value = {"key_id": "test", "owner_id": "u"}
        self.db.responses.insert_one({"response_id": "resp_test", "owner_scope": "credential:other",
                                      "context_messages": []})
        self.assert_terminal_error(self.post(previous_response_id="resp_test"),
                                   404, "response_not_found", "conversation")
        self.api.responses_col = None
        self.assert_terminal_error(self.post(previous_response_id="resp_test"),
                                   503, "response_storage_unavailable", "conversation")
        self.api.request_ai.assert_not_called()

    def test_missing_key_collection_and_policy_read_failure(self):
        api = self.api
        api.get_key_doc = self.get_key_doc
        api.api_keys_col = None
        with api.app.test_client() as client:
            headers = {"Authorization": "Bearer synthetic"}
            for collection in (None, self.db.keys):
                api.api_keys_col = collection
                if collection is not None:
                    collection.insert_one({"hash": api.hash_api_key("synthetic"), "course_id": 1})
                    api.users_col = self.db.users
                    api.courses_col = Mock()
                    api.courses_col.find_one.side_effect = RuntimeError("synthetic database detail")
                self.assert_terminal_error(client.get("/v1/models", headers=headers),
                                           503, "authentication_unavailable", "authentication")

    def test_unexpected_pre_dispatch_failure_has_one_terminal_record(self):
        with (patch.object(self.api, "validate_public_request", side_effect=RuntimeError("synthetic database detail")),
              patch.object(self.api.telemetry_store, "record_terminal",
                           wraps=self.api.telemetry_store.record_terminal) as finish):
            self.assert_terminal_error(self.post(), 500, "internal_error", "internal")
            finish.assert_called_once()
        self.api.request_ai.assert_not_called()

    def test_required_terminal_logging_takes_priority_over_rejection(self):
        with patch.object(self.api.telemetry_store, "record_terminal",
                          side_effect=RuntimeError("synthetic database detail")) as finish:
            result = self.post(input=[])
            self.assertEqual(result.status_code, 503)
            self.assertEqual(result.json["error"]["code"], "request_logging_unavailable")
            self.assertIn("x-request-id", result.headers)
            finish.assert_called_once()
            self.api.REQUIRE_REQUEST_LOGGING = False
            self.assertEqual(self.post(input=[]).status_code, 400)
        self.api.request_ai.assert_not_called()

    def test_delivery_of_incomplete_stream_is_not_left_pending(self):
        api = self.api
        stream, _ = make_granite_event_stream(api, [
            {"type": "completed", "telemetry": {"provider": {"stop_reason": "length"}},
             "metadata": {"effective_effort": "medium", "requested_effort": None, "thinking_present": True}},
        ])
        with patch.object(api, "request_ai_stream", return_value=stream):
            response = self.post(stream=True)
            self.assertEqual(decode_sse_events(response)[-1]["type"], "response.incomplete")
        row = self.db.interactions.find_one({"_id": response.headers["x-request-id"]})
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(row["error_type"], "max_output_tokens")
        self.assertEqual(row["delivery"]["status"], "completed")
        self.assertEqual(self.current.document["active_requests"], 0)

    def test_context_write_failure_in_buffered_and_committed_stream(self):
        api = self.api
        api.responses_col = Mock()
        api.responses_col.insert_one.side_effect = RuntimeError("synthetic database detail")
        buffered = self.post(store=True)
        self.assert_terminal_error(buffered, 503, "response_storage_unavailable", "conversation")
        row = self.db.interactions.find_one({"_id": buffered.headers["x-request-id"]})
        self.assertEqual(row["response"]["output_text"], "reply")
        self.assertNotIn("output_text", buffered.json)
        stream, upstream = make_granite_event_stream(api, [
            {"type": "delta", "text": "reply"},
            {"type": "completed", "telemetry": {}, "metadata": {
                "effective_effort": "medium", "requested_effort": None, "thinking_present": False,
            }},
        ])
        with patch.object(api, "request_ai_stream", return_value=stream):
            response = self.post(store=True, stream=True)
            events = decode_sse_events(response)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(events[-1]["type"], "error")
        self.assertEqual(events[-1]["code"], "response_storage_unavailable")
        self.assertNotIn("response.completed", [event["type"] for event in events])
        row = self.db.interactions.find_one({"_id": response.headers["x-request-id"]})
        self.assertEqual((row["state"], row["outcome"], row["error_stage"]),
                         ("terminal", "failed", "conversation"))
        self.assertEqual(row["response"]["output_text"], "reply")
        self.assertEqual(self.current.document["active_requests"], 0)
        upstream.close.assert_called_once()

    def test_rotation_continuation_scope(self):
        scope = self.api.response_owner_scope
        old = {"key_id": "stable", "hash": "a"}
        self.assertEqual(scope(old), "credential:stable")
        self.assertNotEqual(scope(old), scope(dict(old, credential_id="rotated")))

    def test_pending_call_budget_preserves_exchange_or_returns_context_error(self):
        api = self.api
        tool = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
        call = {"function": {"name": "lookup", "arguments": {}}}
        with patch.object(api, "request_ai", return_value={
            "output_text": "", "tool_calls": [call], "model": api.PUBLIC_MODEL, "metadata": {},
        }):
            first = self.post(input="lookup", store=True, tools=[tool])
        cid = first.json["output"][0]["call_id"]
        followup = {"previous_response_id": first.json["id"], "input": [
            {"type": "function_call_output", "call_id": cid, "output": "ok"},
        ]}
        history = self.db.responses.find_one({"response_id": first.json["id"]})["context_messages"]
        size = sum(map(api.message_character_count, history + followup["input"]))
        api.MAX_CONTEXT_CHARS = size - 1
        for stream in (True, False):
            with patch.object(api, "request_ai_stream") as upstream:
                self.assert_terminal_error(self.post(**followup, stream=stream),
                                           400, "input_too_large", "validation")
                upstream.assert_not_called()
        api.request_ai.assert_not_called()
        api.MAX_CONTEXT_CHARS = size
        self.assertEqual(self.post(**followup).status_code, 200)
        self.assertEqual(api.request_ai.call_args.args[0]["input"], history + followup["input"])

    def test_multiple_text_blocks_include_separators_in_budget(self):
        blocks = [{"type": "input_text", "text": text} for text in ("ab", "cd")]
        messages = [{"role": "user", "content": blocks}]
        self.api.MAX_CONTEXT_CHARS = 4
        self.assert_terminal_error(self.post(input=messages), 400, "input_too_large", "validation")
        self.api.request_ai.assert_not_called()
        self.api.MAX_CONTEXT_CHARS = 5
        self.assertEqual(self.post(input=messages).status_code, 200)

    def test_history_trimming(self):
        self.api.MAX_CONTEXT_CHARS = 5
        history = [{"role": "user", "content": "long prompt"}, {"role": "assistant", "content": "ok"}]
        retained, omitted = self.api.bounded_history_messages(history, [])
        self.assertEqual((retained, omitted), ([], 2))
        recent = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        self.assertEqual(self.api.bounded_history_messages(history + recent, [], "abc"), (recent, 2))
        self.assertEqual(self.api.bounded_history_messages(history + recent, [], "abcd"), ([], 4))

    def test_recent_messages_are_bounded_before_materialization(self):
        self.api.messages_col = Mock()
        self.api.messages_col.find.return_value = iter([{"n": 2}, {"n": 1}])
        self.assertEqual(self.api.load_recent_messages("c", "u"), [{"n": 1}, {"n": 2}])
        self.api.messages_col.find.assert_called_once_with(
            {"conversation_id": "c", "user_id": "u", "status": {"$in": ["sent", None]}},
            sort=[("created_at", -1), ("_id", -1)], limit=20,
        )

    def test_replay_only_uses_matching_complete_sent_pairs(self):
        def row(role, text, turn=None, status="sent"):
            return {"role": role, "content": text, "turn_id": turn, "status": status}

        rows = [
            row("assistant", "clipped"),
            row("user", "old"), row("assistant", "answer"),
            row("user", "unfinished", "1"), row("assistant", "unrelated", "2"),
            row("user", "pending", "3", "pending"), row("assistant", "partial", "3", "failed"),
            row("user", "new", "4"), row("assistant", "reply", "4"),
            row("user", "orphan", "5"),
        ]
        messages = self.api.messages_to_granite_input(rows)
        self.assertEqual([m["content"][0]["text"] for m in messages], ["old", "answer", "new", "reply"])

    def test_image_followup_output_limit(self):
        image = json.loads(IMAGE_INPUT_FIXTURE.read_text())["input"]
        first = self.post(input=image, store=True)
        self.assertEqual(first.status_code, 200)
        followup = {"previous_response_id": first.json["id"]}
        self.assertEqual(self.post(**followup).status_code, 200)
        self.assertEqual(self.api.request_ai.call_args.args[0]["max_output_tokens"], 12288)
        explicit = self.post(**followup, max_output_tokens=12288)
        self.assertEqual(explicit.status_code, 200)
        self.assertEqual(self.api.request_ai.call_args.args[0]["max_output_tokens"], 12288)
        self.api.request_ai.reset_mock()
        self.api.MAX_CONTEXT_CHARS = 3
        rejected = self.post(**followup, max_output_tokens=12288)
        self.assert_terminal_error(rejected, 400, "invalid_value", "validation")
        self.assertEqual(rejected.json["error"]["param"], "max_output_tokens")
        self.api.request_ai.assert_not_called()
        self.assertEqual(self.post(**followup).status_code, 200)
        self.assertEqual(self.api.request_ai.call_args.args[0]["max_output_tokens"], 8192)

    def test_image_budget_removes_whole_turns_and_preserves_current_input(self):
        api = self.api
        image = {"type": "input_image", "byte_length": 20, "width": 10, "height": 2}
        prompt = {"role": "user", "content": [image]}
        history = [prompt, {"role": "assistant", "content": "earlier"}]
        for field in ("MAX_IMAGE_BYTES", "MAX_IMAGE_PIXELS", "MAX_IMAGE_TOTAL_BYTES",
                      "MAX_IMAGE_TOTAL_PIXELS", "MAX_IMAGES_PER_REQUEST"):
            with self.subTest(field=field), patch.object(api, field, 1 if field == "MAX_IMAGES_PER_REQUEST" else 30):
                current = [prompt]
                if field in ("MAX_IMAGE_BYTES", "MAX_IMAGE_PIXELS"):
                    setattr(api, field, 19)
                    current = api.normalize_input_messages("text")
                self.assertEqual(api.bounded_history_messages(history, current), ([], 2))

    def enable_web(self):
        api = self.api
        api.is_trusted_web_request = lambda key: True
        api.get_forwarded_user_context = lambda: {"user_id": "u"}
        api.get_chat_user_context = lambda key: {"user_id": "u"}
        api.conversations_col = self.db.conversations
        api.messages_col = self.db.messages
        cid = "existing"
        api.conversations_col.insert_one({"user_id": "u", "conversation_id": cid})
        return cid

    def test_history_pages_preserve_order_privacy_and_full_export(self):
        api = self.api
        cid = self.enable_web()
        api.DB_BACKEND = "mongita"
        image = dict(type="input_image", mime_type="image/png", image_base64="QUJDRA==", byte_length=4)
        for i in range(5):
            api.save_message(cid, "u", "user", str(i), input_images=[image], status="failed")
        api.messages_col.update_many({}, {"$set": {"created_at": "same"}})
        other = dict(user_id="other", conversation_id=cid, role="user", input_images=[image])
        foreign = str(api.messages_col.insert_one(other).inserted_id)
        path = f"/conversations/{cid}"
        with api.app.test_client() as client, patch.object(api, "HISTORY_PAGE_SIZE", 2):
            def page(**fields):
                return client.post(path, json={"page": True, **fields})

            latest = page().json
            self.assertNotIn("QUJDRA", str(latest))
            self.assertEqual([m["content"] for m in latest["messages"]], ["3", "4"])
            middle = page(before=latest["before"]).json
            self.assertEqual([m["content"] for m in middle["messages"]], ["1", "2"])
            first = page(before=middle["before"]).json
            self.assertIsNone(first["before"])
            message, = first["messages"]
            self.assertEqual((message["content"], message["image_count"]), ("0", 1))
            self.assertIn("QUJDRA", page(attachment_id=message["attachment_id"]).json["input_images"][0]["image_url"])
            self.assertEqual(page(attachment_id=foreign).status_code, 404)
            self.assertEqual(page(before=foreign).status_code, 404)
            self.assertEqual(page(before={"$ne": None}).status_code, 400)
            self.assertEqual(page(attachment_id="invalid").status_code, 400)
            exported = client.post(path + "/export", json={}).json["messages"]
            self.assertEqual(len(exported), 5)
            self.assertIn("QUJDRA", str(exported))

    def test_private_history_outages_return_json_without_database_details(self):
        api = self.api
        cid = self.enable_web()
        routes = [f"/conversations/{cid}", f"/conversations/{cid}/export"]
        with api.app.test_client() as client, self.assertLogs(api.app.logger, level="WARNING") as logs:
            for collection, method, paths in (
                (api.conversations_col, "find", ["/conversations/list"]),
                (api.conversations_col, "find_one", routes),
                (api.messages_col, "find", routes),
            ):
                with patch.object(collection, method, side_effect=RuntimeError("synthetic database detail")):
                    for path in paths:
                        result = client.post(path, json={})
                        self.assertEqual(result.status_code, 503)
                        self.assertIsInstance(result.json["error"], str)
                        self.assertNotIn("synthetic database detail", str(result.json))
            self.assertEqual(client.post("/conversations/missing", json={}).status_code, 404)
        self.assertNotIn("synthetic database detail", str(logs.output))

    def test_timestamp_failure_does_not_lose_prompt_or_duplicate_assistant(self):
        api = self.api
        cid = self.enable_web()
        update = api.conversations_col.update_one

        def fail_timestamp(query, operation):
            if "updated_at" in operation["$set"]:
                raise RuntimeError("synthetic database detail")
            return update(query, operation)

        stream, _ = make_granite_event_stream(api, [
            {"type": "delta", "text": "reply"},
            {"type": "completed", "telemetry": {}, "metadata": {
                "effective_effort": "medium", "requested_effort": None, "thinking_present": False,
            }},
        ])
        with (patch.object(api.conversations_col, "update_one", side_effect=fail_timestamp),
              patch.object(api, "request_ai_stream", return_value=stream),
              self.assertLogs(api.app.logger, level="WARNING") as logs):
            self.assertEqual(self.post(store=True, conversation_id=cid).status_code, 200)
            response = self.post(store=True, stream=True, conversation_id=cid)
            self.assertEqual(decode_sse_events(response)[-1]["type"], "response.completed")
        self.assertNotIn("synthetic database detail", str(logs.output))
        rows = api.load_conversation_messages(cid, "u")
        self.assertEqual([(m["role"], m["status"]) for m in rows],
                         [("user", "sent"), ("assistant", "sent")] * 2)
        self.assertEqual(len(api.messages_to_granite_input(rows)), 4)
        self.assertIsNone(api.conversations_col.find_one({"conversation_id": cid})["active_turn"])

    def test_image_only_prompt_does_not_copy_an_earlier_message(self):
        cid = self.enable_web()
        image = json.loads(IMAGE_INPUT_FIXTURE.read_text())["input"][0]["content"][1]
        messages = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "answer"},
                    {"role": "user", "content": [image]}]
        result = self.post(input=messages, store=True, conversation_id=cid)
        self.assertEqual(result.status_code, 200)
        row = self.db.interactions.find_one({"_id": result.headers["x-request-id"]})
        self.assertEqual(row["request"]["input_text"], "")
        prompt = self.api.load_conversation_messages(cid, "u")[0]
        self.assertEqual(prompt["content"], "")
        self.assertEqual(len(prompt["input_images"]), 1)
        self.assertEqual(self.post(store=True, conversation_id=cid).status_code, 200)
        self.assertEqual(self.api.request_ai.call_args.args[0]["input"][0]["content"], prompt["input_images"])

    def test_web_stream_holds_claim_until_completion_or_disconnect(self):
        api = self.api
        self.enable_web()
        for disconnect in (True, False):
            stream, upstream = make_granite_event_stream(api, [
                {"type": "delta", "text": "reply"},
                {"type": "completed", "telemetry": {}, "metadata": {
                    "effective_effort": "medium", "requested_effort": None, "thinking_present": False,
                }},
            ])
            with patch.object(api, "request_ai_stream", return_value=stream):
                response = self.post(input="first", store=True, stream=True)
                cid = response.headers["X-Rocky-Conversation-Id"]
                try:
                    second = self.post(input="overlap", store=True, conversation_id=cid)
                    self.assertEqual(second.status_code, 409)
                    if not disconnect:
                        self.assertEqual(decode_sse_events(response)[-1]["type"], "response.completed")
                finally:
                    response.close()
            upstream.close.assert_called_once()
            retry = self.post(input="retry", store=True, conversation_id=cid)
            self.assertEqual(retry.status_code, 200)
            history = api.request_ai.call_args.args[0]["input"]
            self.assertEqual([m["content"][0]["text"] for m in history],
                             ["retry"] if disconnect else ["first", "reply", "retry"])
            self.assertEqual(self.current.document["active_requests"], 0)

    def test_stream_losing_its_claim_does_not_commit_or_unlock_other_worker(self):
        api = self.api
        cid = self.enable_web()
        stream, upstream = make_granite_event_stream(api, [
            {"type": "delta", "text": "reply"},
            {"type": "completed", "telemetry": {}, "metadata": {
                "effective_effort": "medium", "requested_effort": None, "thinking_present": False,
            }},
        ])
        with patch.object(api, "request_ai_stream", return_value=stream):
            response = self.post(input="first", store=True, stream=True, conversation_id=cid)
            owner = {"conversation_id": cid, "user_id": "u"}
            self.db.conversations.update_one(owner, {"$set": {"active_turn": "new"}})
            events = decode_sse_events(response)
        self.assertEqual(events[-1]["code"], "conversation_busy")
        self.assertEqual(self.db.conversations.find_one(owner)["active_turn"], "new")
        self.assertEqual(api.load_recent_messages(cid, "u"), [])
        upstream.close.assert_called_once()

    def test_web_image_followup_and_error_recovery(self):
        api = self.api
        cid = self.enable_web()
        def send(**fields):
            return self.post(store=True, conversation_id=cid, **fields)

        image = json.loads(IMAGE_INPUT_FIXTURE.read_text())["input"]
        image[0]["content"] = [image[0]["content"][1]]
        self.assertEqual(send(input=image).status_code, 200)
        self.assertEqual(send(max_output_tokens=12288).status_code, 200)
        self.assertTrue(api.messages_contain_images(api.request_ai.call_args.args[0]["input"]))
        api.ENABLE_IMAGE_INPUT = False
        self.assertEqual(send(max_output_tokens=12288).status_code, 400)
        with patch.object(api, "request_ai", return_value=api.model_failure("timeout")) as model:
            self.assertEqual(send(input="failure").status_code, 504)
            self.assertEqual(len(model.call_args.args[0]["input"]), 3)
        self.assertEqual(send(input="retry").status_code, 200)
        history = api.request_ai.call_args.args[0]["input"]
        self.assertEqual([m["content"][0]["text"] for m in history], ["hi", "reply", "retry"])
        self.assertTrue(any(m["status"] == "failed" for m in api.load_conversation_messages(cid, "u")))

    def test_expired_worker_cannot_complete_or_release_a_newer_turn(self):
        api = self.api
        cid = self.enable_web()
        old, new = {"request_id": "old"}, {"request_id": "new"}
        api.get_or_create_conversation("u", cid, "", interaction=old)
        self.db.conversations.update_one({"conversation_id": cid}, {"$set": {"turn_expires": 0}})
        api.get_or_create_conversation("u", cid, "", interaction=new)
        with self.assertRaises(api.ConversationBusy):
            api.renew_web_turn(old)
        api.release_web_turn(old)
        self.assertEqual(self.db.conversations.find_one({"conversation_id": cid})["active_turn"], "new")
        api.release_web_turn(new)
        self.assertIsNone(self.db.conversations.find_one({"conversation_id": cid})["active_turn"])

    def test_overlapping_turns(self):
        api = self.api
        cid = self.enable_web()
        entered, release = Event(), Event()
        seen = {}

        def generate(payload, **kwargs):
            texts = [item["content"][0]["text"] for item in payload["input"]]
            seen[texts[-1]] = texts
            if texts[-1] == "first":
                entered.set()
                self.assertTrue(release.wait(5))
            return {"output_text": "reply " + texts[-1], "model": QWEN4_MODEL, "metadata": {}}

        api.request_ai.side_effect = generate
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.post, input="first", store=True, conversation_id=cid)
            try:
                self.assertTrue(entered.wait(3))
                second = self.post(input="second", store=True, conversation_id=cid)
            finally:
                release.set()
            self.assertEqual(first.result().status_code, 200)
        self.assert_terminal_error(second, 409, "conversation_busy", "conversation")
        self.assertNotIn("second", seen)
        self.assertEqual(self.db.messages.count_documents({}), 2)
        retry = self.post(input="second", store=True, conversation_id=cid)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(seen["second"], ["first", "reply first", "second"])
