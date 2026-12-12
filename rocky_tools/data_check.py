"""Aggregate-only preflight. No application imports that initialize storage."""
from datetime import datetime, timedelta, timezone

from backend.storage import backend_indexes
from rocky_common.course_keys import key_is_active, key_slot, is_integer
from rocky_common.course_ids import course_high_water


def required_indexes():
    yield from backend_indexes()
    # Additional indexes owned by the public API, not the website backend.
    yield "conversations", [("conversation_id", 1), ("user_id", 1)], {"unique": True}
    yield "conversations", [("user_id", 1), ("updated_at", -1)], {}
    yield "messages", [("conversation_id", 1), ("user_id", 1), ("created_at", 1), ("_id", 1)], {}
    yield "responses", [("response_id", 1), ("owner_scope", 1)], {"unique": True}
    yield "telemetry_interactions", [("state", 1), ("received_at", 1)], {}
    yield "telemetry_interactions", [("credential.key_id", 1), ("received_at", -1)], {}
    yield "rate_limit_windows", [("expires_at", 1)], {"expireAfterSeconds": 0}


def missing_indexes(db):
    indexes = {}
    for name, fields, options in required_indexes():
        if name not in indexes:
            indexes[name] = list(db[name].list_indexes())
        if not any(
            list(index["key"].items()) == fields
            and not index.get("hidden") and not index.get("sparse")
            and all(index.get(k) == options.get(k)
                    for k in ("partialFilterExpression", "expireAfterSeconds"))
            and bool(index.get("unique")) == bool(options.get("unique"))
            for index in indexes[name]
        ):
            yield name, fields


def norm(value):
    return str(value or "").strip().lower()


def inspect_data(db, now=None):
    report = dict.fromkeys((
        "duplicate_emails", "duplicate_user_ids", "invalid_accounts",
        "duplicate_course_ids", "invalid_courses", "identity_mismatches",
        "unlinked_email_keys", "duplicate_key_slots", "invalid_course_keys",
        "missing_courses", "missing_groups", "missing_people",
        "otherwise_active_above_handout_limit", "pending_course_audits",
        "noncanonical_emails", "duplicate_whitelist_emails", "duplicate_enrollments",
        "legacy_course_keys", "historical_slot_conflicts", "unfinished_key_issues",
    ), 0)
    report["empty_application_data"] = int(not any(
        db[name].find_one({}, {"_id": 1}) for name in ("users", "courses", "api_keys", "whitelist_users")))
    high = course_high_water(db)
    counter = db.counters.find_one({"_id": "course_id"})
    value = (counter or {}).get("value")
    report["missing_course_counter"] = int(bool(high and not counter))
    report["invalid_or_stale_course_counter"] = int(bool(counter) and (
        not is_integer(value) or not high <= value <= 2**53 - 1))
    approved = set()
    for row in db.whitelist_users.find({}, {"email": 1}):
        email = norm(row.get("email"))
        report["noncanonical_emails"] += int(not email or row.get("email") != email)
        report["duplicate_whitelist_emails"] += int(email in approved)
        approved.add(email)
    accounts = {}
    by_email = {}
    for user in db.users.find({}, {"id": 1, "email": 1, "is_admin": 1, "is_active": 1}):
        uid, email = norm(user.get("id")), norm(user.get("email"))
        if not uid or not email:
            report["invalid_accounts"] += 1
            continue
        report["noncanonical_emails"] += int(user["email"] != email)
        report["duplicate_emails"] += int(email in by_email)
        report["duplicate_user_ids"] += int(uid in accounts)
        accounts[uid] = user
        by_email[email] = uid

    courses, codes = {}, {}
    for course in db.courses.find({}, {field: 1 for field in (
        "id", "code", "members", "groups", "instructor_id", "instructor_email",
        "ta_ids", "ta_emails", "instructor_handout_limit", "is_active",
    )}):
        cid = norm(course.get("id"))
        if (not cid or not all(isinstance(course.get(k, []), list)
                               for k in ("members", "groups", "ta_ids", "ta_emails"))
                or not all(isinstance(row, dict) for field in ("members", "groups")
                           for row in course.get(field, []))):
            report["invalid_courses"] += 1
            continue
        if not is_integer(course.get("id")) or not 1 <= course["id"] <= 2**53 - 1:
            report["invalid_courses"] += 1
        report["duplicate_course_ids"] += int(cid in courses)
        courses[cid] = course
        if course.get("code"):
            codes[norm(course["code"])] = cid
        identities = [(course.get("instructor_id"), course.get("instructor_email"))]
        enrolled = set()
        for member in course.get("members", []):
            uid, email = norm(member.get("id")), norm(member.get("email"))
            aliases = {uid, email, by_email.get(email), norm(accounts.get(uid, {}).get("email"))} - {"", None}
            report["duplicate_enrollments"] += int(not enrolled.isdisjoint(aliases))
            enrolled.update(aliases)
            identities.append((uid, email))
        for identifier, address in identities:
            uid, email = norm(identifier), norm(address)
            if (email in by_email and by_email[email] != uid) or (
                uid in accounts and email and norm(accounts[uid]["email"]) != email
            ) or (uid in by_email and by_email[uid] != uid):
                report["identity_mismatches"] += 1
        tas = set(map(norm, course.get("ta_ids", [])))
        for email in set(map(norm, course.get("ta_emails", []))) | tas:
            if email in by_email and by_email[email] not in tas:
                report["identity_mismatches"] += 1

    slots = set()
    historical = set()
    fields = ("issue_pending", "course_id", "c_id", "owner_id", "owner_type", "slot_index", "key_name",
              "owner_revision", "revoked_at", "deleted_at", "is_active", "disabled_reason", "expire", "expires_at")
    for key in db.api_keys.find({}, dict.fromkeys(fields, 1)):
        retired = key.get("deleted_at") or key.get("revoked_at")
        if "course_id" not in key and "c_id" not in key:
            continue
        if not is_integer(key.get("course_id")) and key.get("c_id"):
            report["legacy_course_keys"] += 1
        cid = norm(key.get("course_id")) or codes.get(norm(key.get("c_id")))
        course = courses.get(cid)
        if not course and retired:
            continue
        if not course:
            report["missing_courses"] += 1
            continue
        kind = norm(key.get("owner_type")) or "person"
        owner = norm(key.get("owner_id"))
        try:
            slot = key_slot(key)
        except ValueError:
            slot = 0
        if kind not in ("person", "group") or not owner or slot < 1:
            report["invalid_course_keys"] += 1
            continue
        canonical = by_email.get(owner, owner) if kind == "person" else owner
        identity = (cid, kind, canonical, slot)
        if retired:
            report["historical_slot_conflicts"] += int(identity in historical or identity in slots)
            historical.add(identity)
            continue
        report["unfinished_key_issues"] += int(bool(key.get("issue_pending")))
        report["historical_slot_conflicts"] += int(identity in historical)
        report["duplicate_key_slots"] += int(identity in slots)
        slots.add(identity)
        if kind == "group":
            if not any(norm(g.get("id")) == owner for g in course.get("groups", [])):
                report["missing_groups"] += 1
                continue
        else:
            report["unlinked_email_keys"] += int(owner != canonical)
            account = accounts.get(canonical, {})
            aliases = {owner, canonical, norm(account.get("email"))} - {""}
            staff = [course.get("instructor_id"), course.get("instructor_email"),
                     *course.get("ta_ids", []), *course.get("ta_emails", [])]
            if aliases.intersection(map(norm, staff)):
                continue
            if not any(aliases & {norm(m.get("id")), norm(m.get("email"))}
                       for m in course.get("members", [])):
                if not account.get("is_admin"):
                    report["missing_people"] += 1
                continue
            if account.get("is_active") is False:
                continue
        cap = course.get("instructor_handout_limit", 2)
        if is_integer(cap) and slot > cap:
            # Check the old effective permission, ignoring only the newly enforced ceiling.
            if key_is_active(key, course=dict(course, instructor_handout_limit=slot)):
                report["otherwise_active_above_handout_limit"] += 1

    # Website dates are ISO UTC strings; telemetry uses BSON UTC dates.
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(minutes=10)
    report["stale_pending_messages"] = db.messages.count_documents(
        {"status": "pending", "created_at": {"$lt": cutoff.isoformat()}})
    report["stale_received_interactions"] = db.telemetry_interactions.count_documents(
        {"state": "received", "received_at": {"$lt": cutoff}})
    report["pending_course_audits"] = db.courses.count_documents(
        {"_pending_audit_events.0": {"$exists": True}})
    for name in ("api_keys", "users", "whitelist_users"):
        report[f"pending_{name}_audits"] = db[name].count_documents(
            {"_pending_audit_events.0": {"$exists": True}})
    report["missing_or_incompatible_indexes"] = sum(1 for _ in missing_indexes(db))
    return report
