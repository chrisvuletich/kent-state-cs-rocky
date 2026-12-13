"""Backend policy and analytics regressions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock, patch

from backend import telemetry_analytics as analytics
from backend.course_actions import RosterBusy, reconcile_course_members_for_user
from backend.route_handlers import courses
from rocky_common.course_keys import key_is_active
from test_support import BackendTestCase, main


class PolicyBaseline(BackendTestCase):
    path = "/courses/3/api-key/regenerate"

    def setUp(self):
        super().setUp()
        self.uid = self.seeded_user_ids["student.local@kent.edu"]

    def issue(self, **body):
        result = self.client.post(self.path, json=body, headers=self.student_headers)
        self.assertEqual(result.status_code, 200)
        return result.json["key_id"]

    def active(self, key_id):
        return key_is_active(main.api_keys.find_one({"key_id": key_id}), main.courses, main.users)

    def test_group_cleanup_failure(self):
        group = main.courses.find_one({"id": 1})["groups"][0]
        issued = self.client.post("/courses/1/api-key/regenerate", headers=self.admin_headers,
            json={"ownerType": "group", "groupId": group["id"], "slotIndex": 1})
        self.assertEqual(issued.status_code, 200)
        path = f"/courses/1/groups/{group['id']}/members"
        data = {"id": group["memberIds"][0]}
        with patch.object(courses, "_revoke_course_owner_keys", side_effect=RuntimeError("cleanup")):
            self.assertEqual(self.client.delete(path, json=data, headers=self.admin_headers).status_code, 200)
        self.assertNotIn(data["id"], main.courses.find_one({"id": 1})["groups"][0]["memberIds"])
        self.client.delete(path, json=data, headers=self.admin_headers)
        self.assertFalse(self.active(issued.json["key_id"]))

    def test_late_cleanup_spares_new_group_key(self):
        before = main.courses.find_one({"id": 1})
        group = before["groups"][0]
        path = "/courses/1/api-key/regenerate"
        body = {"ownerType": "group", "groupId": group["id"], "slotIndex": 1}
        first = self.client.post(path, headers=self.admin_headers, json=body)
        self.assertEqual(first.status_code, 200)
        with patch.object(courses, "_revoke_course_owner_keys") as delayed:
            removed = self.client.delete(f"/courses/1/groups/{group['id']}/members",
                headers=self.admin_headers, json={"id": group["memberIds"][0]})
            self.assertEqual(removed.status_code, 200)
        self.assertFalse(self.active(first.json["key_id"]))
        replacement = self.client.post(path, headers=self.admin_headers, json=body)
        self.assertEqual(replacement.status_code, 200)
        self.assertEqual(courses._revoke_course_owner_keys(*delayed.call_args.args), 0)
        self.assertTrue(self.active(replacement.json["key_id"]))

    def test_delete_does_not_reset_cooldown(self):
        self.issue(slotIndex=1)
        body = {"ownerType": "person", "ownerId": self.uid, "slotIndex": 1}
        deleted = self.client.delete("/courses/3/api-key", headers=self.student_headers, json=body)
        self.assertEqual(deleted.status_code, 200)
        retry = self.client.post(self.path, headers=self.student_headers, json={"slotIndex": 1})
        self.assertEqual(retry.status_code, 429)

    def test_reenrollment_after_interrupted_cleanup(self):
        key = self.issue(slotIndex=1)
        with patch.object(courses, "_revoke_course_owner_keys", side_effect=RuntimeError("cleanup")):
            self.assertEqual(self.client.delete("/courses/3/members", json={"id": self.uid}, headers=self.admin_headers).status_code, 200)
        self.assertFalse(self.active(key))
        response = self.client.post("/courses/3/members", headers=self.admin_headers,
            json={"members": [{"email": "student.local@kent.edu"}]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.active(key))

    def test_reimport_zero_limit(self):
        key = self.issue(slotIndex=1)
        response = self.client.patch("/courses/3/instructor-handout-limit",
            json={"instructorHandoutLimit": 0}, headers=self.admin_headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.active(key))
        response = self.client.post("/courses/3/members", headers=self.admin_headers,
            json={"members": [{"email": "student.local@kent.edu"}]})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.active(key))

    def test_partial_delete(self):
        key = self.issue(slotIndex=1)
        result = self.client.delete("/courses/3/api-key", headers=self.admin_headers,
                                    json={"ownerType": "person", "slotIndex": 1})
        self.assertEqual(result.status_code, 400)
        self.assertTrue(self.active(key))

    def test_slot_name_collision(self):
        response = self.client.patch(f"/courses/3/members/{self.uid}/key-limit",
                                     headers=self.admin_headers, json={"keyLimit": 2})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(self.issue(slotIndex=1), self.issue(slotIndex=2))

    def test_name_only_rotation_skips_cooldown(self):
        self.issue(slotIndex=1)
        result = self.client.post(self.path, headers=self.student_headers, json={"keyName": "other"})
        self.assertEqual(result.status_code, 429)

    def test_rotation_race(self):
        key = self.issue(slotIndex=1)
        main.api_keys.update_one({"key_id": key}, {"$set": {"created": "2000-01-01T00:00:00Z"}})
        barrier = Barrier(2)
        original = main.regenerate_course_api_key

        def overlap(*args, **kwargs):
            barrier.wait(5)
            return original(*args, **kwargs)

        def rotate(_):
            with main.app.test_client() as client:
                return client.post(self.path, headers=self.student_headers, json={"slotIndex": 1}).status_code

        with patch.object(main, "regenerate_course_api_key", overlap), ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(rotate, range(2)), [200, 409])

    def test_pending_user_key_after_login(self):
        email = "pending.local@kent.edu"
        self.client.post("/courses/3/members", headers=self.admin_headers, json={"members": [{"email": email}]})
        issued = self.client.post(self.path, headers=self.admin_headers, json={"ownerId": email, "slotIndex": 1})
        self.assertEqual(issued.status_code, 200)
        user = dict(id="new", email=email, is_active=True)
        main.users.insert_one(user)
        reconcile_course_members_for_user(main.courses, user)
        headers = {**self.student_headers, "X-Rocky-User-Email": email}
        response = self.client.get("/courses/3/api-keys", headers=headers)
        self.assertEqual([row["key_id"] for row in response.json], [issued.json["key_id"]])
        retry = self.client.post(self.path, headers=headers, json={"slotIndex": 1})
        self.assertEqual(retry.status_code, 429)
        self.assertTrue(self.active(issued.json["key_id"]))

    def test_pending_key_waits_for_roster_commit(self):
        email = "waiting.local@kent.edu"
        self.client.post("/courses/3/members", headers=self.admin_headers, json={"members": [{"email": email}]})
        issued = self.client.post(self.path, headers=self.admin_headers, json={"ownerId": email, "slotIndex": 1})
        self.assertEqual(issued.status_code, 200)
        query = {"key_id": issued.json["key_id"]}
        user = dict(id="new", email=email, is_active=True)
        main.users.insert_one(user)
        with patch("backend.course_actions.save_course_changes", return_value=False) as save:
            with self.assertRaises(RosterBusy):
                reconcile_course_members_for_user(main.courses, user)
            self.assertEqual(save.call_count, 3)
        self.assertEqual(main.api_keys.find_one(query)["owner_id"], email)
        reconcile_course_members_for_user(main.courses, user)
        self.assertEqual(main.api_keys.find_one(query)["owner_id"], user["id"])

    def test_roster_import_cannot_reassign_existing_account(self):
        course = main.courses.find_one({"id": 3})
        member = next(m for m in course["members"] if m.get("id") == self.uid)
        member["id"] = "different-account"
        main.courses.update_one({"id": 3}, {"$set": {"members": course["members"]}})
        result = self.client.post("/courses/3/members", headers=self.admin_headers,
                                  json={"members": [{"email": member["email"]}]})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(main.courses.find_one({"id": 3})["members"], course["members"])

    def test_bootstrap_instructor_identity(self):
        email = "bootstrap@kent.edu"
        main.courses.insert_one(dict(id=900, instructor_id=email, instructor_email=email,
                                     api_only_bootstrap=True, members=[]))
        user = dict(id="new", email=email, is_active=True)
        main.users.insert_one(user)
        reconcile_course_members_for_user(main.courses, user)
        self.assertEqual(main.courses.find_one({"id": 900})["instructor_id"], "new")

    def test_deleted_course_id_reuse(self):
        def create(name):
            return self.client.post("/courses", headers=self.admin_headers, json={
                "name": name, "instructorId": self.seeded_user_ids["instructor.local@kent.edu"]}).json["id"]
        cid = create("First")
        self.assertEqual(self.client.delete(f"/courses/{cid}", headers=self.admin_headers).status_code, 200)
        self.assertGreater(create("Second"), cid)

    def test_duplicate_inactive_user(self):
        data = dict(email="new@kent.edu", first_name="New", last_name="User", is_active=False)
        for code in (200, 409):
            self.assertEqual(self.client.post("/users", headers=self.admin_headers, json=data).status_code, code)
        rows = list(main.users.find({"email": data["email"]}))
        self.assertEqual([row["is_active"] for row in rows], [False])

    def test_admin_setting_target(self):
        response = self.client.patch("/user-settings/themePreference", headers=self.admin_headers,
                                     json={"userId": self.uid, "value": "dark"})
        self.assertEqual(response.status_code, 200)
        admin = main.users.find_one({"email": "admin.local@kent.edu"})
        self.assertEqual(admin["settings"]["themePreference"], "light")
        self.assertEqual(main.users.find_one({"id": self.uid})["settings"]["themePreference"], "dark")

    def test_key_audit_failure(self):
        with patch.object(main.api_history, "insert_one", side_effect=RuntimeError("audit unavailable")):
            key = self.issue(slotIndex=1)
        stored = main.api_keys.find_one({"key_id": key})
        self.assertTrue(self.active(key))
        self.assertEqual(stored["_pending_audit_events"][0]["event_type"], "generate-key")
        self.assertNotIn(stored["hash"], str(stored["_pending_audit_events"]))

    def test_metadata_audit(self):
        uid = self.seeded_user_ids["instructor.alt@kent.edu"]
        result = self.client.patch("/courses/3/metadata", headers=self.admin_headers, json={"instructorId": uid})
        self.assertEqual(result.status_code, 200)
        event = main.api_history.find_one({"course_id": 3, "event_type": "course-metadata-updated"})
        self.assertEqual(event["meta"]["changes"]["instructor_id"]["after"], uid)

    def test_bulk_delete_requires_admin_and_exact_confirmation(self):
        key = self.issue(slotIndex=1)
        body = {"confirm": "DELETE ALL KEYS"}
        for headers, data, status in ((self.student_headers, body, 403),
                                      (self.admin_headers, {}, 400),
                                      (self.admin_headers, dict(body, ownerId=self.uid), 400)):
            response = self.client.delete("/courses/3/api-keys", headers=headers, json=data)
            self.assertEqual(response.status_code, status)
            self.assertTrue(self.active(key))
        self.assertEqual(self.client.delete("/courses/3/api-keys", headers=self.admin_headers,
                                            json=body).status_code, 200)
        self.assertFalse(self.active(key))

    def test_key_edits_reject_conflicting_owner_aliases(self):
        key = self.issue(slotIndex=1)
        body = {"ownerType": "person", "ownerId": self.uid, "owner_id": "someone-else", "slotIndex": 1}
        for method, suffix in (("POST", "/regenerate"), ("PATCH", "/status"), ("DELETE", "")):
            response = self.client.open("/courses/3/api-key" + suffix, method=method,
                headers=self.admin_headers, json=dict(body, isActive=False))
            self.assertEqual(response.status_code, 400)
            self.assertTrue(self.active(key))

    def test_handout_does_not_relink_keys_in_other_courses(self):
        row = {"course_id": 1, "owner_type": "person", "owner_id": "student.local@kent.edu", "slot_index": 1}
        main.api_keys.insert_one(row)
        result = self.client.post(self.path, headers=self.admin_headers, json={"ownerId": self.uid})
        self.assertEqual(result.status_code, 200)
        self.assertIsNotNone(main.api_keys.find_one(row))

    def test_inactive_owner_key_cannot_be_enabled(self):
        self.issue(slotIndex=1)
        main.users.update_one({"id": self.uid}, {"$set": {"is_active": False}})
        result = self.client.patch("/courses/3/api-key/status", headers=self.admin_headers,
            json={"ownerType": "person", "ownerId": self.uid, "slotIndex": 1, "isActive": True})
        self.assertEqual(result.status_code, 403)

    def test_invalid_slots_never_rotate_slot_one(self):
        for slot in (False, True, 0, -1, 1.1, "1", None):
            result = self.client.post(self.path, headers=self.student_headers, json={"slotIndex": slot})
            self.assertEqual(result.status_code, 400)
        self.assertTrue(self.active(self.issue(slotIndex=1)))

    def test_settings_read_is_pure_and_conflicts_are_rejected(self):
        with patch.object(main.users, "update_one", side_effect=AssertionError("read wrote data")):
            self.assertEqual(self.client.get("/user-settings", headers=self.student_headers).status_code, 200)
        result = self.client.patch("/user-settings/themePreference", headers=self.admin_headers,
            json={"userId": self.uid, "email": "admin.local@kent.edu", "value": "dark"})
        self.assertEqual(result.status_code, 400)

    def test_stale_admin_cannot_demote_last_admin(self):
        target = self.seeded_user_ids["admin.local@kent.edu"]
        headers = {**self.student_headers, "X-Rocky-User-Is-Admin": "true"}
        result = self.client.put(f"/users/{target}", headers=headers, json={"role": "student"})
        self.assertEqual(result.status_code, 403)
        self.assertTrue(main.users.find_one({"id": target})["is_admin"])

    def test_whitelist_cannot_disable_current_admin(self):
        email = "external@example.invalid"
        row = dict(id="ext", email=email, role="admin", is_admin=True, is_active=True)
        main.users.insert_one(dict(row))
        main.whitelist_users.insert_one(dict(row))
        headers = {**self.admin_headers, "X-Rocky-User-Email": email}
        path = "/auth/microsoft/whitelist/ext"
        self.assertEqual(self.client.patch(path, headers=headers, json={"role": "student"}).status_code, 409)
        self.assertEqual(self.client.delete(path, headers=headers).status_code, 409)
        self.assertTrue(main.users.find_one({"email": email})["is_active"])

    def test_cleanup_failure_does_not_report_committed_delete_as_failed(self):
        key = self.issue(slotIndex=1)
        with patch.object(main.courses, "delete_many", side_effect=RuntimeError("down")):
            result = self.client.delete("/courses/3", headers=self.admin_headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client.get("/courses/3", headers=self.admin_headers).status_code, 404)
        self.assertFalse(self.active(key))

    def test_replay_multiple_sources_after_audit_outage(self):
        from backend.route_handlers.audit import audit_backlog
        db = main.users.database
        with patch.object(main.api_history, "insert_one", side_effect=RuntimeError("down")):
            self.issue(slotIndex=1)
            self.assertEqual(self.client.put(f"/users/{self.uid}", headers=self.admin_headers,
                                             json={"role": "instructor"}).status_code, 200)
            self.assertEqual(self.client.delete("/courses/3", headers=self.admin_headers).status_code, 200)
        self.assertEqual(self.client.get("/courses/3", headers=self.admin_headers).status_code, 404)
        self.assertEqual(sum(audit_backlog(db).values()), 3)
        count = main.api_history.count_documents({})
        for _ in range(2):
            self.assertFalse(any(audit_backlog(db, apply=True).values()))
            self.assertEqual(main.api_history.count_documents({}), count + 3)

    def test_current_analytics_without_projection(self):
        main.telemetry_current.delete_many({})
        response = self.client.get("/analytics/current", headers=self.admin_headers)
        self.assertGreater(main.users.count_documents({}), 0)
        self.assertEqual(response.json["registered_users"], main.users.count_documents({}))

    def test_wait_plus_generation(self):
        now = datetime.now(timezone.utc)
        main.telemetry_interactions.delete_many({})
        main.telemetry_interactions.insert_many([
            {"state": "received", "received_at": now - timedelta(seconds=age)}
            for age in (245, 375, 376)
        ])
        counts = analytics.open_interaction_counts(main.telemetry_interactions, now, 375)
        self.assertEqual(counts, {"active_requests": 2, "unresolved_interactions": 1})

    def test_queue_rejection_is_not_inference(self):
        metrics = analytics.metric_accumulator()
        analytics.add_row(metrics, {"operation": "responses.create", "outcome": "failed",
            "inference_dispatched_at": datetime.now(timezone.utc), "queue": {"status": "queue_full"}})
        self.assertEqual(metrics["inference_dispatches"], 0)

    def test_usage_query_failure_never_retries_unbounded(self):
        collection = Mock()
        collection.find.side_effect = [RuntimeError("query failed"), []]
        with self.assertRaisesRegex(RuntimeError, "query failed"):
            analytics.user_usage_summary(collection, ["user"])
        collection.find.assert_called_once()
        self.assertIn("$or", collection.find.call_args.args[0])

    def test_export_stops_on_first_extra_match(self):
        reads = []
        received = datetime.now(timezone.utc) - timedelta(minutes=1)

        def rows(query):
            for number in range(5):
                reads.append(number)
                yield {"received_at": received, "_id": str(number)}

        with patch.object(main.telemetry_interactions, "find", side_effect=rows), \
                patch.object(main.content_handlers, "_export_records", side_effect=AssertionError):
            response = self.client.get("/analytics/export?limit=1", headers=self.admin_headers)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(len(reads), 2)
