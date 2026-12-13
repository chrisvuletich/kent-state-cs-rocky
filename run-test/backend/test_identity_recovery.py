"""Regression tests for interrupted writes and cross-collection identity changes."""
from unittest.mock import patch

from backend.route_handlers.audit import audit_backlog
from rocky_common.course_keys import key_is_active
from test_support import BackendTestCase, main


class AccountRecoveryTests(BackendTestCase):
    approval = "/auth/microsoft/whitelist"
    login = "/auth/microsoft/login"
    external = dict(email="returning@example.invalid", firstName="Test", lastName="Person")

    def setUp(self):
        super().setUp()
        previous = main.settings.enable_microsoft_oauth
        object.__setattr__(main.settings, "enable_microsoft_oauth", True)
        self.addCleanup(object.__setattr__, main.settings, "enable_microsoft_oauth", previous)

    def approve(self, role="student"):
        result = self.client.post(self.approval, headers=self.admin_headers, json=dict(self.external, role=role))
        self.assertEqual(result.status_code, 201)
        return self.approval + "/" + result.json["entry"]["id"]

    def test_role_change_cannot_interleave_with_first_login(self):
        path = self.approve("instructor")
        insert = main.users.insert_one

        def overlap(row):
            with main.app.test_client() as other:
                edit = other.patch(path, headers=self.admin_headers, json={"role": "student"})
                self.assertEqual(edit.status_code, 409)
            return insert(row)

        with patch.object(main.users, "insert_one", side_effect=overlap):
            self.assertEqual(self.client.post(self.login, json=self.external).status_code, 200)
        retry = self.client.patch(path, headers=self.admin_headers, json={"role": "student"})
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(self.client.post(self.login, json=self.external).json["user"]["role"], "student")

    def test_readmission_uses_current_role_and_retains_user_id(self):
        path = self.approve("instructor")
        first = self.client.post(self.login, json=self.external).json["user"]
        self.assertEqual(self.client.delete(path, headers=self.admin_headers).status_code, 200)
        self.assertEqual(self.client.post(self.login, json=self.external).status_code, 403)
        self.approve()
        current = self.client.post(self.login, json=self.external).json["user"]
        self.assertEqual(current["id"], first["id"])
        self.assertTrue(current["is_active"])
        self.assertEqual(current["role"], "student")

    def test_readmission_does_not_undo_separate_suspension(self):
        path = self.approve()
        uid = self.client.post(self.login, json=self.external).json["user"]["id"]
        result = self.client.put("/users/" + uid, headers=self.admin_headers, json={"is_active": False})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client.delete(path, headers=self.admin_headers).status_code, 200)
        self.approve()
        self.assertFalse(self.client.post(self.login, json=self.external).json["user"]["is_active"])

    def test_pending_removal_hidden_until_audit_delivery_then_can_readmit(self):
        path = self.approve()
        email = self.external["email"]
        with patch.object(main.api_history, "insert_one", side_effect=RuntimeError("offline")):
            self.assertEqual(self.client.delete(path, headers=self.admin_headers).status_code, 200)
            self.assertTrue(main.whitelist_users.find_one({"email": email})["removed_at"])
            self.assertEqual(self.client.post(self.login, json=self.external).status_code, 403)
            self.assertNotIn(email, [r["email"] for r in self.client.get(self.approval, headers=self.admin_headers).json])
        for _ in range(2):
            self.assertFalse(any(audit_backlog(main.users.database, apply=True).values()))
        self.assertEqual(main.api_history.count_documents({"event_type": "whitelist-removed"}), 1)
        self.assertIsNone(main.whitelist_users.find_one({"email": email}))
        self.approve()


class KeyRecoveryTests(BackendTestCase):
    path = "/courses/3/api-key"

    def setUp(self):
        super().setUp()
        self.uid = self.seeded_user_ids["student.local@kent.edu"]
        self.target = dict(ownerType="person", ownerId=self.uid, slotIndex=1)

    def issue(self):
        result = self.client.post(self.path + "/regenerate", headers=self.student_headers, json=self.target)
        self.assertEqual(result.status_code, 200)
        return result.json["key_id"]

    def active(self, key_id):
        return key_is_active(main.api_keys.find_one({"key_id": key_id}), main.courses, main.users)

    def test_missed_suspension_sweep_does_not_revive_old_key(self):
        key = self.issue()
        with patch.object(main.api_keys, "update_one", side_effect=RuntimeError("offline")):
            self.assertEqual(self.client.put("/users/" + self.uid, headers=self.admin_headers,
                                             json={"is_active": False}).status_code, 200)
        self.assertFalse(self.active(key))
        self.assertEqual(self.client.put("/users/" + self.uid, headers=self.admin_headers,
                                         json={"is_active": True}).status_code, 200)
        self.assertFalse(self.active(key))
        self.assertEqual(self.issue(), key)
        self.assertTrue(self.active(key))

    def test_explicit_reenable_after_account_reactivation(self):
        key = self.issue()
        for value in (False, True):
            result = self.client.put("/users/" + self.uid, headers=self.admin_headers, json={"is_active": value})
            self.assertEqual(result.status_code, 200)
            self.assertFalse(self.active(key))
        result = self.client.patch(self.path + "/status", headers=self.admin_headers,
                                   json=dict(self.target, isActive=True))
        self.assertEqual(result.status_code, 200)
        self.assertTrue(self.active(key))

    def test_full_audit_backlog_does_not_replace_current_key(self):
        key = self.issue()
        query = {"key_id": key}
        original = main.api_keys.find_one(query)["hash"]
        main.api_keys.update_one(query, {"$set": {"created": "2000-01-01T00:00:00Z",
                                                   "_pending_audit_events": [{"_id": i} for i in range(100)]}})
        failed = self.client.post(self.path + "/regenerate", headers=self.student_headers, json=self.target)
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(main.api_keys.find_one(query)["hash"], original)
        self.assertTrue(self.active(key))

    def test_admin_personal_key_uses_same_policy_for_reenable(self):
        admin_id = self.seeded_user_ids["admin.local@kent.edu"]
        issued = self.client.post(self.path + "/regenerate", headers=self.admin_headers, json={})
        self.assertEqual(issued.status_code, 200)
        for enabled in (False, True):
            result = self.client.patch(self.path + "/status", headers=self.admin_headers,
                json=dict(self.target, ownerId=admin_id, isActive=enabled))
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.active(issued.json["key_id"]), enabled)

    def test_closing_course_during_rotation_allows_retry_without_cooldown(self):
        key_id = self.issue()
        main.api_keys.update_one({"key_id": key_id}, {"$set": {"created": "2000-01-01T00:00:00Z"}})
        original = main.regenerate_course_api_key

        def close_before_write(*args, **kwargs):
            main.courses.update_one({"id": 3}, {"$set": {"is_active": False}})
            return original(*args, **kwargs)

        with patch.object(main, "regenerate_course_api_key", side_effect=close_before_write):
            failed = self.client.post(self.path + "/regenerate", headers=self.student_headers, json=self.target)
        self.assertEqual(failed.status_code, 409)
        self.assertNotIn("api_key", failed.json)
        main.courses.update_one({"id": 3}, {"$set": {"is_active": True}})
        self.assertFalse(self.active(key_id))
        self.assertEqual(main.api_history.count_documents({"event_type": "generate-key", "course_id": 3}), 1)
        self.assertEqual(self.issue(), key_id)
        self.assertTrue(self.active(key_id))

    def test_code_only_key_never_authenticates(self):
        main.courses.update_one({"id": 3}, {"$set": {"code": "SHARED"}})
        main.api_keys.insert_one(dict(key_id="old", hash="synthetic", c_id="SHARED",
                                      owner_id=self.uid, owner_type="person", slot_index=1))
        self.assertFalse(self.active("old"))
        self.assertTrue(self.active(self.issue()))
        result = self.client.delete(self.path + "s", headers=self.admin_headers, json={"confirm": "DELETE ALL KEYS"})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(self.active("old"))


class RosterRecoveryTests(BackendTestCase):
    email = "student.local@kent.edu"

    def setUp(self):
        super().setUp()
        self.uid = self.seeded_user_ids[self.email]

    def login(self):
        previous = main.settings.enable_microsoft_oauth
        object.__setattr__(main.settings, "enable_microsoft_oauth", True)
        self.addCleanup(object.__setattr__, main.settings, "enable_microsoft_oauth", previous)
        return self.client.post("/auth/microsoft/login", json={
            "email": self.email, "firstName": "Test", "lastName": "Student",
        })

    def create(self, members):
        return self.client.post("/courses", headers=self.admin_headers, json={
            "name": "Test course", "instructorId": self.seeded_user_ids["instructor.local@kent.edu"],
            "members": members})

    def test_creation_rejects_conflicting_or_duplicate_members(self):
        for members in ([dict(id=self.uid, email="student.alt1@kent.edu")],
                        [dict(id=self.uid), dict(email=self.email)]):
            self.assertEqual(self.create(members).status_code, 400)

    def test_id_only_import_keeps_one_enrollment_and_no_false_additions(self):
        course = self.create([dict(id=self.uid, key_limit=0)]).json
        member = course["members"][0]
        del member["email"]
        main.courses.update_one({"id": course["id"]}, {"$set": {"members": [member]}})
        result = self.client.post(f"/courses/{course['id']}/members", headers=self.admin_headers,
                                  json={"members": [{"email": self.email}]})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(result.json["members"]), 1)
        current = result.json["members"][0]
        self.assertEqual(current["email"], self.email)
        self.assertEqual(current["key_limit"], 0)
        self.assertEqual(current["enrollment_id"], member["enrollment_id"])
        self.assertFalse(main.api_history.find_one({"event_type": "course-members-added", "course_id": course["id"]}))

    def test_conflicted_roster_does_not_block_other_courses(self):
        main.courses.update_one({"id": 1}, {"$set": {"members": [dict(id=self.uid, email="other@kent.edu")]}})
        main.courses.update_one({"id": 3}, {"$set": {"members": [dict(email=self.email)]}})
        result = self.login()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(main.courses.find_one({"id": 1})["members"][0]["email"], "other@kent.edu")
        self.assertEqual(main.courses.find_one({"id": 3})["members"][0]["id"], self.uid)

    def test_historical_aliases_do_not_block_login(self):
        for owner in (self.uid, self.email):
            main.api_keys.insert_one(dict(owner_id=owner, owner_type="person", course_id=3, slot_index=7,
                                          deleted_at="yesterday"))
        result = self.login()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(main.api_keys.count_documents({"course_id": 3, "slot_index": 7}), 2)

    def test_repeated_removal_only_records_one_event(self):
        for _ in range(2):
            result = self.client.delete("/courses/3/members", json={"id": self.uid}, headers=self.admin_headers)
            self.assertEqual(result.status_code, 200)
        self.assertEqual(main.api_history.count_documents({"course_id": 3, "event_type": "course-member-removed"}), 1)

    def test_course_delete_does_not_count_deleted_keys(self):
        main.api_keys.update_many({"course_id": 3}, {"$set": {"deleted_at": "yesterday"}})
        result = self.client.delete("/courses/3", headers=self.admin_headers)
        self.assertEqual(result.status_code, 200)
        event = main.api_history.find_one({"event_type": "course-deleted", "course_id": 3})
        self.assertEqual(event["meta"]["changes"]["keys_invalidated"], 0)
