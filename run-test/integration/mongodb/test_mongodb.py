"""Explicit release gate: spawn a disposable local mongod, never accept a URI."""
import io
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
from uuid import uuid4

from bson.int64 import Int64
from pymongo import MongoClient, monitoring
from rocky_common.course_keys import key_is_active
from pymongo.errors import DuplicateKeyError

import manage
from backend.course_actions import (KeyConflict, reconcile_course_members_for_user,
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

    def started(self, event):
        self.names.add(event.command_name)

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

    def load_chat_api(self):
        backend_tests = Path(__file__).resolve().parents[2] / "backend"
        with patch.object(sys, "path", [str(backend_tests), *sys.path]):
            from test_api_rocky_route_contract import load_api_with_test_initialization_seam
        api = load_api_with_test_initialization_seam({"ROCKY_REQUIRE_REQUEST_LOGGING": "true"})
        db = self.db
        api.telemetry_store = api.TelemetryStore(db.telemetry_interactions, db.telemetry_current)
        self.assertTrue(api.telemetry_store.ensure_indexes())
        api.rate_limiter = api.FixedWindowRateLimiter(db.rate_limit_windows)
        api.responses_col = db.responses
        api.messages_col = db.messages
        api.conversations_col = db.conversations
        api.ensure_chat_indexes()
        return api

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
        self.assertEqual(len(list(missing_indexes(db))), 7)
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
