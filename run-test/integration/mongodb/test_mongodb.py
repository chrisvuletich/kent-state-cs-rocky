"""Explicit release gate: spawn a disposable local mongod, never accept a URI."""
import io
import importlib.util
import logging
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from types import SimpleNamespace

from flask import Flask
from backend.route_handlers.auth import microsoft_login
from backend.telemetry_analytics import request_detail, user_usage_summary
from uuid import uuid4

from bson.int64 import Int64
from pymongo import MongoClient, monitoring
from rocky_common.course_keys import key_is_active
from pymongo.errors import AutoReconnect, DuplicateKeyError

import manage
from backend.course_actions import (KeyConflict, add_course_members, reconcile_course_members_for_user,
                                    regenerate_course_api_key, save_course_changes)
from rocky_common.course_ids import reserve_course_id
from backend.route_handlers.audit import audit_backlog
from backend.route_handlers.audit import flush_course_audit
from backend.storage import collections_from_db, ensure_indexes
from rocky_tools.data_check import inspect_data, missing_indexes, required_indexes
from rocky_tools.database_counts import collect_database_counts


class Commands(monitoring.CommandListener):
    def __init__(self):
        self.names = set()
        self.reads = []

    def started(self, event):
        self.names.add(event.command_name)
        if event.command_name == "find":
            self.reads.append({k: v for k, v in event.command.items()
                               if k in ("find", "filter", "projection", "sort", "limit")})

    def succeeded(self, event):
        pass

    def failed(self, event):
        pass


class MongoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="rocky-test-")
        cls.addClassCleanup(tmp.cleanup)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen([
            "mongod", "--dbpath", tmp.name, "--bind_ip", "127.0.0.1",
            "--port", str(port), "--nounixsocket", "--logpath", tmp.name + "/mongo.log",
        ])
        cls.addClassCleanup(server.wait, timeout=20)
        cls.addClassCleanup(server.terminate)
        cls.commands = Commands()
        cls.client = MongoClient("127.0.0.1", port, directConnection=True,
                                 serverSelectionTimeoutMS=10000, event_listeners=[cls.commands])
        cls.addClassCleanup(cls.client.close)
        # Fail before writes if another process acquired this port.
        if cls.client.admin.command("serverStatus")["pid"] != server.pid:
            raise RuntimeError("Not the disposable mongod")
        cls.local_uri = f"mongodb://127.0.0.1:{port}/?directConnection=true"

    def setUp(self):
        self.db = self.client["rocky_test_" + uuid4().hex]
        ensure_indexes(collections_from_db(self.db))
        self.commands.reads.clear()

    def load_backend(self):
        path = Path(__file__).resolve().parents[3] / "rocky-backend" / "main.py"
        spec = importlib.util.spec_from_file_location("website_test", path)
        backend = importlib.util.module_from_spec(spec)
        settings = SimpleNamespace(app_env="production", enable_preview_login=False, enable_microsoft_oauth=True,
                                   telemetry_unresolved_after_seconds=375)
        with patch("backend.config.get_settings", return_value=settings), \
                patch("backend.storage.build_collections", return_value=collections_from_db(self.db)):
            spec.loader.exec_module(backend)
        return backend

    def assert_indexed_reads(self, max_examined):
        self.assertTrue(self.commands.reads)
        for query in list(self.commands.reads):
            plan = self.db.command("explain", query, verbosity="executionStats")
            self.assertNotIn("COLLSCAN", str(plan["queryPlanner"]["winningPlan"]), query)
            self.assertLessEqual(plan["executionStats"]["totalDocsExamined"], max_examined, query)

    @patch.dict(os.environ, {"ROCKY_INTERNAL_PROXY_SECRET": "", "ROCKY_APP_ENV": "testing"})
    def test_analytics_open_counts_and_bounded_export_reads(self):
        client = self.load_backend().app.test_client()
        self.db.users.insert_one(dict(id="admin", email="admin@kent.edu", role="admin", is_active=True))
        headers = {"X-Rocky-User-Email": "admin@kent.edu", "X-Rocky-User-Is-Admin": "true"}
        now = datetime.now(timezone.utc)
        self.db.telemetry_interactions.insert_many([
            dict(_id=str(i), state="terminal", received_at=now - timedelta(seconds=60 + i),
                 actor={"user_id": str(i)}, request={"input_text": f"prompt {i}", "body": "unused"},
                 response={"body": "older reply"}) for i in range(30)
        ])
        self.db.telemetry_interactions.insert_many([
            dict(state="received", received_at=now - timedelta(seconds=age)) for age in (280, 480)
        ])
        snapshot = client.get("/analytics/current", headers=headers)
        self.assertEqual(snapshot.status_code, 200)
        self.assertEqual(snapshot.json["registered_users"], 1)
        self.assertEqual(snapshot.json["active_requests"], 1)
        self.assertEqual(snapshot.json["unresolved_interactions"], 1)
        self.assert_indexed_reads(2)

        def export(extra=""):
            self.commands.reads.clear()
            result = client.get("/analytics/export?limit=1" + extra, headers=headers)
            return result, [q for q in self.commands.reads if q["find"] == "telemetry_interactions"]

        rejected, reads = export()
        self.assertEqual(rejected.status_code, 413)
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["limit"], 2)
        self.assertIn("received_at", reads[0]["filter"])
        self.assertEqual([k for k in reads[0]["projection"] if k.startswith(("request.", "response."))],
                         ["request.model"])
        accepted, reads = export("&user_id=15")
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(len(reads), 2)
        self.assertEqual(reads[1]["filter"], {"_id": {"$in": ["15"]}})
        record, = accepted.json["records"]
        self.assertEqual((record["prompt"], record["response"]), ("prompt 15", "older reply"))
        empty, reads = export("&flagged=true")
        self.assertEqual(empty.json["count"], 0)
        self.assertEqual(reads[0]["filter"]["review.flagged"], True)
        self.assertEqual(reads[0]["limit"], 2)
        plan = self.db.command("explain", reads[0], verbosity="executionStats")
        self.assertEqual(plan["executionStats"]["totalDocsExamined"], 0)
        self.commands.reads.clear()
        recent = client.get("/analytics/requests?limit=1", headers=headers).json
        self.assertEqual(recent["matched"], 32)
        self.assertEqual([r["request_id"] for r in recent["requests"]], ["0"])
        latest = self.commands.reads[-1]
        self.assertEqual(latest["limit"], 1)
        self.assertEqual(latest["sort"], {"received_at": -1})
        self.assert_indexed_reads(1)
        for outcome in ("active", "unresolved"):
            page = client.get(f"/analytics/requests?outcome={outcome}", headers=headers).json
            self.assertEqual(page["matched"], 1)
            self.assertEqual(page["requests"][0]["outcome"], outcome)

    @patch.dict(os.environ, {"ROCKY_INTERNAL_PROXY_SECRET": "", "ROCKY_APP_ENV": "testing"})
    def test_audit_export_limits_history_and_batches_only_referenced_people(self):
        client = self.load_backend().app.test_client()
        self.db.users.insert_many([dict(id=str(i), email=f"person{i}@kent.edu", first_name=f"Person{i}",
                                        role="admin" if i == 0 else "student") for i in range(250)])
        headers = {"X-Rocky-User-Email": "person0@kent.edu", "X-Rocky-User-Is-Admin": "true"}
        self.db.api_history.insert_many([
            dict(u_id=str(i), created="2026-08-02T14:25:00Z", c_id="CS.1",
                 event_type="course-created" if i == 17 else "user-created") for i in range(250)
        ])
        self.commands.reads.clear()
        response = client.get("/audit/export?format=json&date_from=2026-08-02&date_to=2026-08-02"
                              "&action=COURSE&course=CS.1&role=student&limit=1", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["user_name"] for r in response.json["records"]], ["Person17"])
        history = next(q for q in self.commands.reads if q["find"] == "api_history")
        self.assertEqual(history["filter"]["event_type"], {"$in": ["course-created"]})
        self.assertIn("created", history["filter"])
        self.assert_indexed_reads(1)

    def test_session_and_visible_courses_use_bounded_indexed_reads(self):
        backend = self.load_backend()
        client = backend.app.test_client()
        db = self.db
        db.users.insert_many([dict(id=str(i), email=f"user{i}@kent.edu", first_name=f"Person{i}",
                                   is_active=i != 2) for i in range(400)])
        db.courses.insert_many([dict(id=i, members=[dict(id=str(i))]) for i in range(1, 400)])
        db.courses.update_one({"id": 2}, {"$set": {"ta_ids": ["1"]}})
        db.courses.update_one({"id": 3}, {"$set": {"instructor_id": "1"}})
        db.courses.update_one({"id": 4}, {"$set": {"instructor_id": "1", "deleted_at": "now"}})
        db.api_keys.insert_many([dict(course_id=i, owner_type="person", owner_id=str(i),
                                      slot_index=1, hash=f"synthetic-{i}") for i in range(1, 400)])
        headers = {"X-Rocky-User-Email": "user1@kent.edu"}
        with patch.dict(os.environ, {"ROCKY_INTERNAL_PROXY_SECRET": "", "ROCKY_APP_ENV": "testing"}):
            self.commands.reads.clear()
            session = client.get("/auth/session-user?email=User1@kent.edu")
            self.assertEqual(session.json["id"], "1")
            self.assertEqual([q["find"] for q in self.commands.reads], ["users"])
            self.assert_indexed_reads(1)
            self.commands.reads.clear()
            response = client.get("/courses", headers=headers)
            self.assertEqual(response.status_code, 200)
            courses = {c["id"]: c for c in response.json}
            self.assertEqual(set(courses), {1, 2, 3})
            self.assertEqual(courses[2]["members"][0]["name"], "Person2")
            self.assertFalse(courses[2]["has_api_key"])
            self.assertTrue(courses[3]["has_api_key"])
            self.assertNotIn("synthetic-", response.get_data(as_text=True))
            self.assertEqual([q["find"] for q in self.commands.reads], ["users", "courses", "api_keys", "users"])
            self.assert_indexed_reads(4)
            self.commands.reads.clear()
            self.assertEqual(client.get("/courses/50", headers=headers).status_code, 404)
            self.assertEqual([q["find"] for q in self.commands.reads], ["users", "courses"])
            self.assert_indexed_reads(1)
            with patch.object(backend.courses, "find", side_effect=AutoReconnect("private diagnostic")) as failure:
                response = client.get("/courses", headers=headers)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("private diagnostic", response.get_data(as_text=True))
                failure.assert_called_once()

    def load_chat_api(self):
        backend_tests = Path(__file__).resolve().parents[2] / "backend"
        with patch.object(sys, "path", [str(backend_tests), *sys.path]):
            from test_api_rocky_route_contract import load_api_with_test_initialization_seam
        api = load_api_with_test_initialization_seam({"ROCKY_REQUIRE_REQUEST_LOGGING": "true"})
        db = self.db
        api.telemetry_store = api.TelemetryStore(db.telemetry_interactions, db.telemetry_current)
        self.assertTrue(api.telemetry_store.ensure_indexes())
        api.rate_limiter = api.FixedWindowRateLimiter(db.rate_limit_windows)
        api.DB_BACKEND = "mongodb"
        api.api_keys_col = db.api_keys
        api.courses_col = db.courses
        api.users_col = db.users
        api.responses_col = db.responses
        api.messages_col = db.messages
        api.conversations_col = db.conversations
        api.ensure_chat_indexes()
        return api

    def test_repeat_login_and_usage_avoid_unrelated_records(self):
        db = self.db
        backend = self.load_backend()
        client = backend.app.test_client()
        db.courses.insert_many([dict(id=i, members=[dict(email=f"user{i}@kent.edu")]) for i in range(1, 301)])
        db.api_keys.insert_many([dict(owner_id=str(i), owner_type="person", key_scope="user-default",
                                      key_name="default") for i in range(300)])
        db.telemetry_interactions.insert_many([dict(_id=f"req{i}", actor={"email": f"user{i}@kent.edu"})
                                               for i in range(300)])
        payload = dict(email="user1@kent.edu", firstName="Test", lastName="Student")
        with patch.dict(os.environ, {"ROCKY_INTERNAL_PROXY_SECRET": "", "ROCKY_APP_ENV": "testing",
                                     "ROCKY_HIDDEN_API_KEY_SECRET": "synthetic-test-only"}):
            self.assertEqual(client.post("/auth/microsoft/login", json=payload).status_code, 200)
            self.commands.reads.clear()
            self.commands.names.clear()
            response = client.post("/auth/microsoft/login", json=payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.commands.names, {"find"})
            self.assertEqual([q["find"] for q in self.commands.reads], ["users", "api_keys", "courses", "api_keys"])
            self.assertEqual(self.commands.reads[-1]["filter"]["key_scope"], "user-default")
            self.assert_indexed_reads(1)
        self.commands.reads.clear()
        user_usage_summary(db.telemetry_interactions, [response.json["user"]["id"], payload["email"]])
        self.assertEqual(request_detail(db.telemetry_interactions, "req1")["request_id"], "req1")
        self.assertIsNone(request_detail(db.telemetry_interactions, "missing"))
        self.assertEqual(len(self.commands.reads), 3)
        self.assert_indexed_reads(1)

    def test_batch_roster_keeps_individual_limits_and_pending_names(self):
        self.db.users.insert_many([dict(id=str(i), email=f"user{i}@kent.edu", first_name=f"Name{i}")
                                   for i in range(500)])
        incoming = [dict(id="12", key_limit=0), dict(email="USER30@kent.edu", key_limit=2),
                    dict(email="pending@kent.edu", key_limit=1)]
        course = add_course_members({}, self.db.users, incoming, True, creating=True)
        self.assertEqual([(row["name"], row["key_limit"]) for row in course["members"]],
                         [("Name12", 0), ("Name30", 2), (None, 1)])
        self.assertEqual(len(self.commands.reads), 1)
        self.assert_indexed_reads(2)

    def test_production_probes_detect_index_drift_and_recover(self):
        backend = self.load_backend()
        api = self.load_chat_api()
        db = self.db
        api.ensure_rate_limit_ttl_index(db.rate_limit_windows)
        api.APP_ENV = "production"
        with patch.object(api, "fetch_granite_readiness", return_value=(503, None)), \
                patch("rocky_common.indexes.monotonic", return_value=0) as clock:
            def api_database_ready():
                return api.app.test_client().get("/ready").json["dependencies"]["database"]

            client = backend.app.test_client()
            self.assertTrue(api_database_ready())
            self.assertEqual(client.get("/health").status_code, 200)
            self.commands.names.clear()
            self.assertTrue(api_database_ready())
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertEqual(self.commands.names, {"find"})
            db.courses.drop_index("members.id_1")
            clock.return_value = 31
            self.assertEqual(client.get("/health").status_code, 503)
            self.assertTrue(api_database_ready())  # API-only installation does not need roster search.
            ensure_indexes(collections_from_db(db))
            self.assertEqual(client.get("/health").status_code, 200)
            db.responses.drop_indexes()
            clock.return_value = 62
            self.assertFalse(api_database_ready())
            api.ensure_chat_indexes()
            self.assertTrue(api_database_ready())
            with patch.object(backend.users, "find_one", side_effect=AutoReconnect("outage")):
                self.assertEqual(client.get("/health").status_code, 503)

    def test_conversation_claim_has_one_winner_across_workers(self):
        api = self.load_chat_api()
        owner = {"conversation_id": "c", "user_id": "u"}
        api.conversations_col.insert_one(dict(owner))
        read = api.conversations_col.find_one
        both_read = Barrier(2)

        def read_together(query):
            snapshot = read(query)
            both_read.wait(timeout=5)
            return snapshot

        def claim(request_id):
            interaction = {"request_id": request_id}
            try:
                api.get_or_create_conversation("u", "c", "", interaction=interaction)
            except api.ConversationBusy:
                return None
            return interaction

        with patch.object(api.conversations_col, "find_one", side_effect=read_together), ThreadPoolExecutor(2) as pool:
            winners = [item for item in pool.map(claim, ["one", "two"]) if item]
        self.assertEqual(len(winners), 1)
        self.assertEqual(read(owner)["active_turn"], winners[0]["request_id"])
        self.assertIsNone(api.get_or_create_conversation("other", "c", "", interaction={"request_id": "other"}))
        api.release_web_turn(winners[0])
        self.assertIsNotNone(claim("next"))

    def test_recent_history_is_indexed_bounded_and_stably_ordered(self):
        api = self.load_chat_api()
        db = self.db
        db.messages.insert_many([
            {"_id": n, "created_at": "same", "conversation_id": "c", "user_id": "u",
             "status": "sent" if n < 60 else "failed"} for n in range(65)
        ])
        find = api.messages_col.find
        with patch.object(api.messages_col, "find", wraps=find) as query:
            recent = api.load_recent_messages("c", "u")
        self.assertEqual([m["_id"] for m in recent], list(range(40, 60)))
        self.assertEqual(len(api.load_conversation_messages("c", "u")), 65)
        plan = find(*query.call_args.args, **query.call_args.kwargs).explain()
        self.assertLessEqual(plan["executionStats"]["totalDocsExamined"], 25)
        self.assertNotIn("'stage': 'SORT'", str(plan["queryPlanner"]["winningPlan"]))

    def test_display_history_is_bounded_with_tied_timestamps_and_new_turns(self):
        api = self.load_chat_api()
        owner = dict(conversation_id="c", user_id="u")
        self.db.messages.insert_many([
            dict(**owner, created_at="same", role="user", content=str(n),
                 input_images=[{"image_base64": "not-for-the-list"}]) for n in range(100)
        ])
        latest = api.history_page(owner)
        self.assertNotIn("not-for-the-list", str(latest))
        self.assertEqual(latest["messages"][0]["content"], "70")
        self.db.messages.insert_one(dict(**owner, created_at="z", content="newer"))
        self.commands.reads.clear()
        older = api.history_page(owner, latest["before"])
        self.assertEqual([row["content"] for row in older["messages"]], list(map(str, range(40, 70))))
        query = self.commands.reads[-1]
        self.assertEqual(query["limit"], 31)
        self.assertEqual(query["projection"]["input_images.image_base64"], 0)
        self.assert_indexed_reads(32)
        for wrong in (dict(owner, user_id="other"), dict(owner, conversation_id="other")):
            self.assertIsNone(api.history_page(wrong, latest["before"]))
            self.assertIsNone(api.owned_history_message(wrong, latest["before"], images=True))

    def test_recent_history_skips_a_long_failed_tail(self):
        api = self.load_chat_api()
        documents = [dict(_id=n, created_at="same", conversation_id="c", user_id="u",
                          status="sent" if n < 40 else "failed") for n in range(500)]
        del documents[39]["status"]
        self.db.messages.insert_many(documents)
        self.commands.reads.clear()
        self.assertEqual([row["_id"] for row in api.load_recent_messages("c", "u")], list(range(20, 40)))
        self.assert_indexed_reads(21)

    def test_website_history_fetches_only_images_that_survive_trimming(self):
        api = self.load_chat_api()
        api.DB_BACKEND = "mongodb"
        api.ENABLE_IMAGE_INPUT = True
        api.MAX_IMAGES_PER_REQUEST = 1
        for n in range(2):
            image = {"type": "input_image", "byte_length": 3, "width": 1, "height": 1,
                     "image_base64": ("b2xk", "bmV3")[n]}
            api.save_message("c", "u", "user", "", input_images=[image], turn_id=str(n))
            api.save_message("c", "u", "assistant", "answer", turn_id=str(n))
        recent = api.load_recent_messages("c", "u")
        self.assertNotIn("image_base64", str(recent))
        history = api.messages_to_granite_input(recent)
        payload, _, omitted, retained = api.build_granite_payload_with_context({"input": "hi"}, history)
        self.assertEqual(omitted, 2)
        with patch.object(api.messages_col, "find", wraps=api.messages_col.find) as query:
            api.load_retained_images(retained, "c", "u")
            self.assertEqual(query.call_args.args[0]["_id"]["$in"], [recent[2]["_id"]])
        self.assertEqual(payload["input"][0]["content"], [image])
        self.assertNotIn("_source_id", str(payload))
        exported = api.load_conversation_messages("c", "u")
        self.assertEqual([row["input_images"][0]["image_base64"] for row in exported[::2]],
                         ["b2xk", "bmV3"])
        with self.assertRaises(ValueError):
            api.load_retained_images(history[:2], "c", "different-user")

    def test_public_rejections_finalize_once_and_release_active_count(self):
        api = self.load_chat_api()
        db = self.db
        client = api.app.test_client()
        key = {"key_id": "synthetic", "owner_id": "test"}
        with patch.object(api, "get_key_doc", return_value=key), patch.object(api, "request_ai") as model:
            for fields, status in (
                ({"input": [{"content": [{"type": []}]}]}, 400),
                ({"metadata": {"number": 2**64}}, 400),
                ({"previous_response_id": "resp_unknown"}, 404),
            ):
                response = client.post("/v1/responses", json={
                    "model": api.PUBLIC_MODEL, "input": "hello", **fields,
                })
                self.assertEqual(response.status_code, status)
                row = db.telemetry_interactions.find_one({"_id": response.headers["x-request-id"]})
                self.assertEqual((row["state"], row["outcome"]), ("terminal", "rejected"))
                self.assertEqual(row["response"]["body"], response.json)
            model.assert_not_called()
        current = db.telemetry_current.find_one({})
        self.assertEqual(current["active_requests"], 0)
        self.assertEqual(current["interactions_received_total"], 3)
        self.assertEqual(current["interactions_rejected_total"], 3)

    def test_archive_restore_to_separate_database(self):
        db = self.db
        restored = self.client["rocky_restore_" + uuid4().hex]
        for name, fields, options in required_indexes():
            db[name].create_index(fields, **options)
        db.users.insert_one(dict(id="one", email="u@example.invalid"))
        db.courses.insert_one(dict(id=1, instructor_id="one"))
        db.api_keys.insert_one(dict(course_id=1, owner_type="person", owner_id="one", slot_index=1))
        db.api_history.insert_one(dict(course_id=1, event_type="course-created"))
        db.telemetry_interactions.insert_one(dict(state="terminal"))
        self.assertEqual(reserve_course_id(db, 10), 10)
        archive = subprocess.check_output([
            "mongodump", "--uri", self.local_uri, "--db", db.name, "--archive", "--gzip", "--quiet",
        ], timeout=30)
        subprocess.run([
            "mongorestore", "--uri", self.local_uri, "--archive", "--gzip", "--quiet", "--stopOnError",
            "--nsFrom", db.name + ".*", "--nsTo", restored.name + ".*",
        ], input=archive, check=True, timeout=30)
        self.assertEqual(collect_database_counts(collections_from_db(db)),
                         collect_database_counts(collections_from_db(restored)))
        self.assertEqual(db.api_history.find_one({}), restored.api_history.find_one({}))
        self.assertFalse(any(inspect_data(restored).values()))
        self.assertEqual(reserve_course_id(restored), 11)

    def test_read_only_commands_and_index_drift(self):
        db = self.db
        missing = list(missing_indexes(db))
        self.assertEqual(len(missing), 7)
        self.assertNotIn(("telemetry_interactions", [("state", 1), ("received_at", 1)]), missing)
        for name, fields, options in required_indexes():
            db[name].create_index(fields, **options)
        db.users.insert_one({"email": "synthetic@example.invalid", "id": "one"})
        db.rate_limit_windows.drop_indexes()
        db.rate_limit_windows.create_index("expires_at", expireAfterSeconds=10)
        self.assertEqual(list(missing_indexes(db)), [("rate_limit_windows", [("expires_at", 1)])])
        self.commands.names.clear()
        output = io.StringIO()
        with patch.dict(os.environ, {"ROCKY_APP_ENV": "testing", "ROCKY_DB_BACKEND": "mongodb",
                                     "ROCKY_MONGODB_URI": "unused"}, clear=True), \
                patch.object(manage, "load_command_environment", return_value=True), \
                patch("backend.storage.inspection_client", return_value=self.client), \
                patch.object(self.client, "close"), redirect_stdout(output):
            for command, code in (("check-data", 1), ("database-counts", 0),
                                  ("check-audit", 0), ("repair-audit", 0)):
                self.assertEqual(manage.main([command, "--database", db.name]), code)
        self.assertNotIn("synthetic", output.getvalue())
        self.assertIn("TOTAL", output.getvalue())
        self.assertTrue(self.commands.names <= {"find", "getMore", "aggregate", "listIndexes",
                                                "listCollections", "killCursors"}, self.commands.names)

    def test_key_slot_uniqueness_under_concurrent_insert(self):
        barrier = Barrier(2)
        def insert(_):
            barrier.wait(5)
            try:
                self.db.api_keys.insert_one(dict(course_id=1, owner_type="person",
                                                 owner_id="u", slot_index=1))
                return True
            except DuplicateKeyError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(insert, range(2)), [True, False])

    def test_course_id_high_water_and_concurrent_reservations(self):
        db = self.db
        db.api_history.insert_one({"course_id": 800})
        db.telemetry_interactions.insert_one({"course": {"course_id": Int64(905)}})
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(lambda _: reserve_course_id(db), range(8)))
        self.assertEqual(sorted(ids), list(range(906, 914)))
        with self.assertRaises(ValueError):
            reserve_course_id(db, 905)
        self.assertEqual(reserve_course_id(db, 1000), 1000)

    def test_partial_restore_cannot_recycle_ids(self):
        db = self.db
        db.courses.insert_one(dict(id=Int64(7)))
        db.counters.insert_one(dict(_id="course_id", value=1))
        db.api_history.insert_one(dict(course_id=8))
        db.api_keys.insert_one(dict(course_id=9, owner_id="u"))
        db.telemetry_interactions.insert_one({"course": {"course_id": Int64(10)}})
        report = inspect_data(db)
        self.assertEqual(report["invalid_courses"], 0)
        self.assertEqual(report["invalid_or_stale_course_counter"], 1)
        self.assertEqual(db.counters.find_one({})["value"], 1)
        with self.assertRaises(ValueError):
            reserve_course_id(db, 8)
        self.assertEqual(reserve_course_id(db), 11)
        self.assertEqual(inspect_data(db)["invalid_or_stale_course_counter"], 0)

    def test_preflight_empty_database_aliases_and_long_limits(self):
        db = self.db
        for name, fields, options in required_indexes():
            db[name].create_index(fields, **options)
        self.assertEqual(inspect_data(db)["empty_application_data"], 1)
        address = "one@example.invalid"
        db.users.insert_one(dict(id="u", email=address))
        db.courses.insert_one(dict(id=Int64(3), code="OLD", instructor_handout_limit=Int64(0),
                                   members=[dict(id="u"), dict(email=address)]))
        db.api_keys.insert_one(dict(c_id="OLD", owner_id="u", owner_type="person", slot_index=1))
        for owner in ("u", address):
            db.api_keys.insert_one(dict(course_id=3, owner_id=owner, owner_type="person",
                                        slot_index=2, deleted_at="yesterday"))
        key = dict(course_id=3, owner_id="u", owner_type="person", slot_index=Int64(1))
        self.assertFalse(key_is_active(key, db.courses, db.users))
        report = inspect_data(db)
        self.assertEqual(report["empty_application_data"], 0)
        for label in ("historical_slot_conflicts", "legacy_course_keys", "duplicate_enrollments",
                      "missing_course_counter"):
            self.assertEqual(report[label], 1, label)
        db.courses.update_one({"id": 3}, {"$set": {"instructor_handout_limit": Int64(1)}})
        self.assertTrue(key_is_active(key, db.courses, db.users))

    def test_concurrent_issue_and_rotation_have_one_winner(self):
        keys = self.db.api_keys
        for expected in (None, "rotate"):
            before = keys.find_one({}) if expected else None
            barrier = Barrier(2)

            def issue(_):
                barrier.wait(5)
                try:
                    return regenerate_course_api_key({"id": 1}, keys, "user", expected=before)
                except KeyConflict:
                    return None

            with ThreadPoolExecutor(2) as pool:
                winners = [row for row in pool.map(issue, range(2)) if row]
            self.assertEqual(len(winners), 1)
            self.assertEqual(keys.count_documents({}), 1)
            if before:
                self.assertEqual(before["key_id"], winners[0]["key_id"])
                self.assertNotEqual(before["credential_id"], keys.find_one({})["credential_id"])

    def test_pending_audit_drains_only_after_verified_insert(self):
        db = self.db
        db.api_keys.insert_one({"_pending_audit_events": [{"_id": "one", "event_type": "generate-key"}]})
        db.api_history.insert_one({"_id": "one", "event_type": "conflict"})
        self.assertEqual(audit_backlog(db, apply=True)["api_keys"], 1)
        db.api_history.delete_one({"_id": "one"})
        self.assertEqual(audit_backlog(db)["api_keys"], 1)
        self.assertEqual(db.api_history.count_documents({}), 0)
        self.assertFalse(any(audit_backlog(db, apply=True).values()))
        self.assertFalse(any(audit_backlog(db, apply=True).values()))
        self.assertEqual(db.api_history.count_documents({}), 1)

    def test_two_first_logins_create_one_user_and_hidden_key(self):
        db = self.db
        app = Flask(__name__)
        barrier = Barrier(2)
        users = db.users
        original = users.insert_one

        def overlap(row):
            barrier.wait(5)
            return original(row)

        payload = dict(email="fixture@kent.edu", first_name="Synthetic", last_name="User")
        deps = dict(users=users, api_keys=db.api_keys, courses=db.courses, whitelist_users=db.whitelist_users,
                    settings=SimpleNamespace(enable_microsoft_oauth=True), logger=logging.getLogger(),
                    require_internal_proxy=lambda: (True, None), _normalize_oauth_payload=lambda data: (data, None),
                    _bad_request=None, _is_kent_email=lambda _: True, _default_user_settings=dict,
                    _serialize_user=lambda row: {"id": row["id"]}, normalize_str=str,
                    _is_user_active=lambda row: row.get("is_active", True), _user_role=None,
                    reconcile_course_members_for_user=lambda *args: None)

        def login(_):
            with app.test_request_context("/auth/microsoft/login", method="POST", json=payload):
                return microsoft_login(deps).json["user"]["id"]

        with patch.dict(os.environ, {"ROCKY_HIDDEN_API_KEY_SECRET": "synthetic-test-only"}), \
                patch.object(users, "insert_one", side_effect=overlap), ThreadPoolExecutor(2) as pool:
            ids = list(pool.map(login, range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(users.count_documents({}), 1)
        self.assertEqual(db.api_keys.count_documents({"owner_id": ids[0]}), 1)

    @patch.dict(os.environ, {"ROCKY_INTERNAL_PROXY_SECRET": "", "ROCKY_APP_ENV": "testing",
                             "ROCKY_HIDDEN_API_KEY_SECRET": "synthetic-test-only"})
    def test_classroom_logins_link_independent_members_from_same_snapshot(self):
        from backend import course_actions

        app = self.load_backend().app
        emails = [f"student{i}@kent.edu" for i in range(8)]
        self.db.courses.insert_one(dict(id=1, members=[
            dict(email=email, enrollment_id=str(i), key_limit=1) for i, email in enumerate(emails)
        ]))
        self.db.api_keys.insert_many([dict(course_id=1, owner_type="person", owner_id=email, slot_index=1)
                                      for email in emails])
        barrier = Barrier(len(emails), timeout=10)
        save = course_actions._save_identity

        def simultaneous(*args):
            barrier.wait()
            return save(*args)

        def login(email):
            client = app.test_client()
            result = client.post("/auth/microsoft/login", json=dict(email=email, firstName="Test", lastName="Student"))
            self.assertEqual(result.status_code, 200)
            return result.json["user"]["id"]

        with patch.object(course_actions, "_save_identity", simultaneous), ThreadPoolExecutor(8) as pool:
            ids = list(pool.map(login, emails))
        course = self.db.courses.find_one({"id": 1})
        self.assertCountEqual(course["student_ids"], ids)
        self.assertEqual([m["id"] for m in course["members"]], ids)
        self.assertEqual([m["enrollment_id"] for m in course["members"]], list(map(str, range(8))))
        self.assertCountEqual([k["owner_id"] for k in self.db.api_keys.find({"course_id": 1})], ids)
        for email in emails:
            result = app.test_client().get("/courses", headers={"X-Rocky-User-Email": email})
            self.assertEqual([c["id"] for c in result.json], [1])

    def test_login_links_only_matching_rosters_and_their_handouts(self):
        db = self.db
        user = dict(id="one", email="one@example.invalid")
        db.courses.insert_many([
            dict(id=1, members=[dict(email=user["email"])]),
            dict(id=2, instructor_id=user["email"]),
            dict(id=3, ta_ids=[user["email"]]),
            dict(id=4, members=[dict(id="two", email=user["email"])]),
            dict(id=5, members=[]),
        ])
        for cid in range(1, 6):
            db.api_keys.insert_one(dict(course_id=cid, owner_type="person", owner_id=user["email"], slot_index=1))
        self.assertEqual(reconcile_course_members_for_user(db.courses, user), 3)
        linked = {row["course_id"] for row in db.api_keys.find({"owner_id": "one"})}
        self.assertEqual(linked, {1, 2, 3})
        self.assertEqual(db.courses.find_one({"id": 4})["members"][0]["id"], "two")

    def test_removed_approval_replays_once_and_is_cleaned_up(self):
        db = self.db
        event = {"_id": "remove", "event_type": "whitelist-removed"}
        db.whitelist_users.insert_one(dict(email="former@example.invalid", removed_at="yesterday",
                                           is_active=False, _pending_audit_events=[event]))
        self.assertEqual(audit_backlog(db)["whitelist_users"], 1)
        for _ in range(2):
            self.assertFalse(any(audit_backlog(db, apply=True).values()))
        self.assertEqual(db.whitelist_users.count_documents({}), 0)
        self.assertEqual(db.api_history.count_documents({}), 1)

    def test_duplicate_identity_blocks_startup(self):
        db = self.db
        db.users.drop_index("unique_email")
        db.users.insert_many([dict(id="a", email="one@example.invalid"),
                              dict(id="b", email="one@example.invalid")])
        with self.assertRaisesRegex(RuntimeError, "Required unique index"):
            ensure_indexes(collections_from_db(db))

    def test_account_and_course_conflicts(self):
        db = self.db
        db.courses.drop_index("unique_course_id")  # simulate a pre-upgrade database
        db.users.insert_many([{"id": "u", "email": "a@example.invalid"},
                              {"id": "v", "email": " A@EXAMPLE.INVALID "}])
        db.courses.insert_many([{"id": 1}, {"id": 1}, {"id": 2, "api_only_bootstrap": True,
            "instructor_id": "a@example.invalid", "instructor_email": "a@example.invalid"}])
        report = inspect_data(db)
        for field in ("duplicate_course_ids", "duplicate_emails", "identity_mismatches"):
            self.assertEqual(report[field], 1, field)

    def test_pending_aliases_limits_and_missing_references(self):
        db = self.db
        email = "u@example.invalid"
        db.users.insert_one(dict(id="u", email=email))
        db.courses.insert_one(dict(id=1, code="demo", instructor_handout_limit=0,
            members=[dict(id="u", email=email, key_limit=2)],
            groups=[dict(id="g", is_active=False)]))
        db.api_keys.insert_many([
            dict(course_id=1, owner_id=email, slot_index=1),
            dict(c_id="demo", owner_id="u", slot_index=1, is_active=False),
            dict(course_id=1, owner_id="u", slot_index=2, revoked_at="yesterday"),
            dict(course_id=1, owner_type="group", owner_id="g", slot_index=1),
            dict(course_id=1, owner_type="group", owner_id="gone", slot_index=1),
            dict(course_id=99, owner_id="u", slot_index=1),
        ])
        report = inspect_data(db)
        for field in ("duplicate_key_slots", "otherwise_active_above_handout_limit", "unlinked_email_keys",
                      "missing_courses", "missing_groups"):
            self.assertEqual(report[field], 1, field)

    def test_stale_work_excludes_active_and_finished(self):
        now = datetime.now(timezone.utc)
        for age, finished in ((1, False), (15, True), (15, False)):
            at = now - timedelta(minutes=age)
            self.db.messages.insert_one(dict(created_at=at.isoformat(), status="sent" if finished else "pending"))
            self.db.telemetry_interactions.insert_one(dict(received_at=at, state="terminal" if finished else "received"))
        report = inspect_data(self.db, now)
        self.assertEqual(report["stale_pending_messages"], 1)
        self.assertEqual(report["stale_received_interactions"], 1)

    def test_stale_writer_and_interrupted_audit_delivery(self):
        db = self.db
        db.courses.insert_one({"id": 1, "members": []})
        before = db.courses.find_one({})
        event = {"_id": "event", "course_id": 1}
        after = dict(before, members=[{"id": "u"}], _pending_audit_events=[event])
        self.assertTrue(save_course_changes(db.courses, before, after))
        self.assertFalse(save_course_changes(db.courses, before, dict(before, members=[{"id": "v"}])))
        db.api_history.insert_one(dict(event))  # crash before clearing outbox
        self.assertEqual(inspect_data(db)["pending_course_audits"], 1)
        deps = dict(courses=db.courses, api_history=db.api_history, logger=logging.getLogger())
        self.assertTrue(flush_course_audit(deps, before["_id"]))
        self.assertEqual(db.api_history.count_documents({}), 1)
        self.assertEqual(inspect_data(db)["pending_course_audits"], 0)
