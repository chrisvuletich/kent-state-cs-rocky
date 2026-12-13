from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from bson import ObjectId
from bson.errors import InvalidId
from mongita.collection import Collection as MongitaCollection
from pymongo.errors import DuplicateKeyError

from rocky_common.course_keys import owner_revision, is_integer
from backend.api_key_generator import generate_api_key_id, generate_api_key_pair
from backend.validation import is_valid_email, normalize_str, parse_semester, validate_group_join_settings


def save_course_changes(courses_collection, before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Compare-and-set course edits; stale readers must reload instead of overwriting joins.

    Keep this shared by roster, group, and course-setting writes. Only changed
    fields are written, so unrelated metadata is preserved. No schema revision
    or database transaction is needed for these single-document changes.
    """
    changes = {key: value for key, value in after.items() if key != "_id" and value != before.get(key)}
    guarded = set(changes) | {
        "deleted_at", "groups", "members", "is_active", "instructor_id", "instructor_email",
        "ta_ids", "ta_emails", "instructor_handout_limit",
    }
    expected = {"_id": before["_id"]}
    expected.update({key: {"$eq": before.get(key)} for key in guarded})
    return bool(courses_collection.update_one(
        expected, {"$set": changes or {"id": before["id"]}}
    ).matched_count)


def _normalize_identifier_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []

    normalized_values: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized_value = normalize_str(value).lower()
        if not normalized_value or normalized_value in seen:
            continue
        seen.add(normalized_value)
        normalized_values.append(normalized_value)
    return normalized_values


def _member_email(member: dict[str, Any]) -> str:
    return normalize_str(member.get("email")).lower()


def _member_identifier(member: dict[str, Any]) -> str:
    member_id = normalize_str(member.get("id")).lower()
    if member_id:
        return member_id
    return _member_email(member)


def _member_matches_identifier(member: dict[str, Any], identifier: str) -> bool:
    normalized_identifier = normalize_str(identifier).lower()
    if not normalized_identifier:
        return False
    return _member_identifier(member) == normalized_identifier or _member_email(member) == normalized_identifier


def course_matches_identifier(course: dict[str, Any], identifier: str) -> bool:
    if str(course.get("id")) == identifier:
        return True

    course_object_id = course.get("_id")
    return str(course_object_id) == identifier


def get_course_record(courses_collection, course_id: str):
    try:
        course = courses_collection.find_one({"_id": ObjectId(course_id)})
        if course and not course.get("deleted_at"):
            return course
    except (InvalidId, TypeError):
        pass

    if isinstance(course_id, str) and course_id.isascii() and course_id.isdecimal() and len(course_id) <= 16:
        candidate = courses_collection.find_one({"id": int(course_id)})
        if candidate and not candidate.get("deleted_at") and course_matches_identifier(candidate, course_id):
            return candidate

    return None


def _set_course_member_lists(course: dict[str, Any]) -> None:
    members = course.get("members", []) if isinstance(course.get("members"), list) else []
    student_ids = []
    normalized_members = []

    for member in members:
        if not isinstance(member, dict):
            continue

        member_id = normalize_str(member.get("id"))
        email = _member_email(member)
        if member_id and email and member_id.lower() == email:
            member_id = ""
        name = normalize_str(member.get("name")) or None
        key_limit = member.get("key_limit")
        if not is_integer(key_limit) or key_limit < 0:
            key_limit = 1
        normalized = {
            "id": member_id or None,
            "email": email or None,
            "name": name,
            "key_limit": key_limit,
        }
        if "enrollment_id" in member:
            normalized["enrollment_id"] = member["enrollment_id"]
        normalized_members.append(normalized)
        if member_id:
            student_ids.append(member_id)

    course["members"] = normalized_members
    course["student_ids"] = student_ids

    course["instructor_id"] = normalize_str(course.get("instructor_id")) or None
    instructor_email = normalize_str(course.get("instructor_email")).lower()
    course["instructor_email"] = instructor_email or None
    instructor_name = normalize_str(course.get("instructor"))
    course["instructor"] = instructor_name or "Unknown Instructor"
    course["ta_ids"] = _normalize_identifier_list(course.get("ta_ids"))
    course["ta_emails"] = _normalize_identifier_list(course.get("ta_emails"))

    instructor_identifiers = {
        normalize_str(course.get("instructor_id")).lower(),
        normalize_str(course.get("instructor_email")).lower(),
    }
    instructor_identifiers.discard("")
    course["ta_ids"] = [identifier for identifier in course["ta_ids"] if identifier not in instructor_identifiers]
    course["ta_emails"] = [identifier for identifier in course["ta_emails"] if identifier not in instructor_identifiers]

    instructor_key_limit = course.get("instructor_key_limit")
    if not is_integer(instructor_key_limit) or instructor_key_limit < 0:
        course["instructor_key_limit"] = 2

    course_handout_limit = course.get("instructor_handout_limit")
    if not is_integer(course_handout_limit) or course_handout_limit < 0:
        course["instructor_handout_limit"] = 2

    if not isinstance(course.get("is_active"), bool):
        course["is_active"] = True


def load_accounts(users, identifiers):
    identifiers = identifiers - {""}
    if not identifiers:
        return {}, {}
    queries = [{field: {"$in": sorted(identifiers)}} for field in ("id", "email")]
    if isinstance(users, MongitaCollection):
        rows = (row for query in queries for row in users.find(query))
    else:
        projection = {field: 1 for field in (
            "id", "email", "first_name", "last_name", "name", "is_active",
            "account_revision", "role", "is_admin",
        )}
        rows = users.find({"$or": queries}, projection)
    by_id, by_email = {}, {}
    for row in rows:
        if normalize_str(row.get("id")):
            by_id[row["id"].lower()] = row
        if normalize_str(row.get("email")):
            by_email[row["email"].lower()] = row
    return by_id, by_email


def _lookup_user(users_collection, identifier: str):
    normalized_identifier = normalize_str(identifier)
    if not normalized_identifier:
        return None
    if is_valid_email(normalized_identifier):
        return users_collection.find_one({"email": normalized_identifier.lower()})
    return users_collection.find_one({"id": normalized_identifier}) or users_collection.find_one(
        {"id": normalized_identifier.lower()})


def _is_course_admin(is_admin: bool) -> bool:
    return bool(is_admin)


def _is_course_instructor(course: dict[str, Any], requester_identifier: str) -> bool:
    normalized_identifier = requester_identifier.lower()
    if not normalized_identifier:
        return False
    instructor_identifiers = {
        normalize_str(course.get("instructor_id")).lower(),
        normalize_str(course.get("instructor_email")).lower(),
    }
    instructor_identifiers.discard("")
    return normalized_identifier in instructor_identifiers


def _is_course_ta(course: dict[str, Any], requester_identifier: str) -> bool:
    normalized_identifier = requester_identifier.lower()
    if not normalized_identifier:
        return False

    ta_identifiers = set(_normalize_identifier_list(course.get("ta_ids")))
    ta_identifiers.update(_normalize_identifier_list(course.get("ta_emails")))
    return normalized_identifier in ta_identifiers


def can_manage_people(course: dict[str, Any], requester_identifier: str, requester_is_admin: bool) -> bool:
    return _is_course_admin(requester_is_admin) or _is_course_instructor(course, requester_identifier) or _is_course_ta(course, requester_identifier)


def can_manage_metadata(requester_is_admin: bool) -> bool:
    return _is_course_admin(requester_is_admin)


def can_manage_api_keys(requester_is_admin: bool) -> bool:
    return _is_course_admin(requester_is_admin)


def can_request_api_key(course: dict[str, Any], requester_identifier: str, requester_is_admin: bool) -> bool:
    return _is_course_admin(requester_is_admin) or course_is_visible_to_requester(course, requester_identifier, requester_is_admin)


def resolve_course_key_owner(course: dict[str, Any], owner_type: str, owner_id: str) -> dict[str, str]:
    normalized_owner_type = normalize_str(owner_type).lower() or "person"
    normalized_owner_id = normalize_str(owner_id).lower()
    if normalized_owner_type not in {"person", "group"}:
        raise ValueError("ownerType must be either person or group.")
    if not normalized_owner_id:
        raise ValueError("An API key owner is required.")

    if normalized_owner_type == "group":
        target_group = next(
            (
                group
                for group in course.get("groups", [])
                if isinstance(group, dict)
                and normalize_str(group.get("id")).lower() == normalized_owner_id
            ),
            None,
        )
        if target_group is None:
            raise ValueError("The API key group must belong to this course.")
        return {
            "owner_type": "group",
            "owner_id": normalize_str(target_group.get("id")).lower(),
        }

    instructor_id = normalize_str(course.get("instructor_id") or course.get("instructorId")).lower()
    instructor_email = normalize_str(course.get("instructor_email") or course.get("instructorEmail")).lower()
    if normalized_owner_id in {value for value in (instructor_id, instructor_email) if value}:
        return {"owner_type": "person", "owner_id": instructor_id or instructor_email}

    ta_ids = course.get("ta_ids") if isinstance(course.get("ta_ids"), list) else course.get("taIds") or []
    ta_emails = course.get("ta_emails") if isinstance(course.get("ta_emails"), list) else course.get("taEmails") or []
    for index in range(max(len(ta_ids), len(ta_emails))):
        ta_id = normalize_str(ta_ids[index] if index < len(ta_ids) else "").lower()
        ta_email = normalize_str(ta_emails[index] if index < len(ta_emails) else "").lower()
        if normalized_owner_id in {value for value in (ta_id, ta_email) if value}:
            return {"owner_type": "person", "owner_id": ta_id or ta_email}

    for member in course.get("members", []):
        if not isinstance(member, dict) or not _member_matches_identifier(member, normalized_owner_id):
            continue
        member_id = _member_identifier(member)
        member_email = _member_email(member)
        canonical_id = member_id or member_email
        if canonical_id:
            return {"owner_type": "person", "owner_id": canonical_id}

    raise ValueError("The API key owner must belong to this course.")


def course_is_visible_to_requester(course: dict[str, Any], requester_identifier: str, requester_is_admin: bool) -> bool:
    if _is_course_admin(requester_is_admin):
        return True
    return _is_course_instructor(course, requester_identifier) or _is_course_ta(course, requester_identifier) or any(
        _member_matches_identifier(member, requester_identifier)
        for member in course.get("members", [])
        if isinstance(member, dict)
    )


def filter_visible_courses(courses: list[dict[str, Any]], requester_identifier: str | None, requester_is_admin: bool) -> list[dict[str, Any]]:
    if requester_is_admin:
        return courses
    if not requester_identifier:
        return []
    return [course for course in courses if course_is_visible_to_requester(course, requester_identifier, requester_is_admin)]


def apply_course_metadata_patch(course: dict[str, Any], users_collection, payload: dict[str, Any]) -> dict[str, Any]:
    name = payload.get("name")
    code = payload.get("code")
    has_semester = "semester" in payload
    semester = payload.get("semester")
    color = payload.get("color")
    instructor_id = normalize_str(payload.get("instructorId") or payload.get("instructor_id"))
    instructor_email = normalize_str(payload.get("instructorEmail")).lower()
    ta_ids_payload = payload.get("taIds")
    if ta_ids_payload is None:
        ta_ids_payload = payload.get("ta_ids")

    if name is not None:
        course["name"] = normalize_str(name) or course.get("name", "Untitled Course")
    if code is not None:
        course["code"] = normalize_str(code) or course.get("code", "TBD 0000")
    if has_semester:
        parsed_semester, semester_error = parse_semester(semester)
        if semester_error:
            raise ValueError(semester_error)
        course["semester"] = parsed_semester["display"]
        course["semester_obj"] = None if parsed_semester["term"] == "none" else {"year": parsed_semester["year"], "term": parsed_semester["term"]}
    if color is not None:
        course["color"] = normalize_str(color) or course.get("color", "#1a4a8a")

    if instructor_id or instructor_email:
        identifier = instructor_id or instructor_email
        if identifier:
            user = _lookup_user(users_collection, identifier)
            if not user:
                raise ValueError("Instructor id must match an existing user.")
            instructor_name = f"{normalize_str(user.get('first_name'))} {normalize_str(user.get('last_name'))}".strip() or "Unknown Instructor"
            resolved_email = normalize_str(user.get("email")).lower()
            if instructor_email and instructor_email != resolved_email:
                raise ValueError("Instructor identifiers do not match.")
            resolved_id = normalize_str(user.get("id"))
            course["instructor"] = instructor_name
            course["instructor_id"] = resolved_id or None
            course["instructor_email"] = resolved_email or None

    if ta_ids_payload is not None:
        if not isinstance(ta_ids_payload, list):
            raise ValueError("taIds must be a list.")

        resolved_ta_ids: list[str] = []
        resolved_ta_emails: list[str] = []
        seen_ta_ids: set[str] = set()
        seen_ta_emails: set[str] = set()
        for ta_identifier in ta_ids_payload:
            normalized_ta_identifier = normalize_str(ta_identifier)
            if not normalized_ta_identifier:
                continue

            ta_user = _lookup_user(users_collection, normalized_ta_identifier)
            if not ta_user:
                raise ValueError("Each teacher assistant must match an existing user.")

            resolved_ta_id = normalize_str(ta_user.get("id")).lower()
            resolved_ta_email = normalize_str(ta_user.get("email")).lower()

            if resolved_ta_id and resolved_ta_id not in seen_ta_ids:
                seen_ta_ids.add(resolved_ta_id)
                resolved_ta_ids.append(resolved_ta_id)
            if resolved_ta_email and resolved_ta_email not in seen_ta_emails:
                seen_ta_emails.add(resolved_ta_email)
                resolved_ta_emails.append(resolved_ta_email)

        course["ta_ids"] = resolved_ta_ids
        course["ta_emails"] = resolved_ta_emails

    _set_course_member_lists(course)
    return course


def add_course_members(course: dict[str, Any], users_collection, payload: Any, requester_is_admin: bool, *, creating=False) -> dict[str, Any]:
    if isinstance(payload, dict) and "members" in payload:
        members_payload = payload.get("members")
    else:
        members_payload = payload

    if isinstance(members_payload, dict):
        members_payload = [members_payload]

    if not isinstance(members_payload, list):
        raise ValueError("members must be a list or member object.")

    existing_members = {}
    by_id = {}
    for member in course.get("members", []):
        uid = normalize_str(member.get("id")).lower()
        key = _member_email(member) or uid
        if not key or key in existing_members or (uid and uid in by_id):
            raise ValueError("Conflicting roster entries.")
        existing_members[key] = dict(member)
        if uid:
            by_id[uid] = key

    incoming = []
    identifiers = set()
    for entry in members_payload:
        if not isinstance(entry, dict):
            raise ValueError("each member must be an object.")

        member_id = normalize_str(entry.get("id") or entry.get("memberId") or entry.get("member_id"))
        member_email = normalize_str(entry.get("email")).lower()
        if is_valid_email(member_id):
            if member_email and member_email != member_id.lower():
                raise ValueError("Conflicting account identifiers.")
            member_email = member_id.lower()
            member_id = ""
        if not member_email and not member_id:
            raise ValueError("each member requires an email.")

        incoming.append((member_id, member_email, entry.get("key_limit", 1)))
        identifiers.update((member_id, member_id.lower(), member_email))

    users_by_id, users_by_email = load_accounts(users_collection, identifiers)
    for member_id, member_email, key_limit in incoming:
        user = users_by_id.get(member_id.lower()) if member_id else users_by_email.get(member_email)
        if user:
            resolved_id = normalize_str(user.get("id")) or None
            resolved_email = normalize_str(user.get("email")).lower()
            if member_email and resolved_email != member_email:
                raise ValueError("Conflicting account identifiers.")
            name = f"{normalize_str(user.get('first_name'))} {normalize_str(user.get('last_name'))}".strip() or None
        else:
            if member_id or not is_valid_email(member_email):
                raise ValueError(f"Unknown user: {member_id or member_email}")

            resolved_email = (member_email or member_id).lower()
            resolved_id = None
            name = None

        uid = (resolved_id or "").lower()
        member_key = by_id.get(uid, resolved_email)
        if member_key != resolved_email and resolved_email in existing_members:
            raise ValueError("Conflicting roster entries.")
        existing = existing_members.get(member_key, {})
        if (normalize_str(existing.get("id")).lower() not in ("", uid, resolved_email)
                or _member_email(existing) not in ("", resolved_email)):
            raise ValueError("Conflicting account identifiers.")
        if creating and existing:
            raise ValueError("Duplicate course member.")
        if not existing:
            existing = {"enrollment_id": uuid4().hex,
                        "key_limit": key_limit if creating else 1}
        existing.update(id=resolved_id, email=resolved_email,
                        name=name or existing.get("name"),
                        key_limit=min(course.get("instructor_handout_limit", 2), existing.get("key_limit", 1)))
        if member_key != resolved_email:
            del existing_members[member_key]
        existing_members[resolved_email] = existing
        if uid:
            by_id[uid] = resolved_email

    course["members"] = list(existing_members.values())
    _set_course_member_lists(course)
    return course


def matching_courses(collection, *identifiers):
    """Indexed candidate selection, not authorization. Mongita lacks nested array matching."""
    values = sorted({value for value in identifiers if value})
    if not values:
        return []
    if isinstance(collection, MongitaCollection):
        return collection.find({})
    fields = ("members.id", "members.email", "instructor_id", "instructor_email", "ta_ids", "ta_emails")
    return collection.find({"$or": [{field: {"$in": values}} for field in fields]})


class RosterBusy(Exception):
    """A concurrent roster change prevented linking a pending account."""


def _save_identity(collection, before, course, uid):
    # Different students frequently sign in against the same imported roster.
    # Guard the original entry (including enrollment identity), not its neighbors.
    changed = [i for i, member in enumerate(course.get("members", []))
               if member != before["members"][i]]
    staff_changed = any(course.get(k) != before.get(k) for k in ("instructor_id", "ta_ids"))
    if (not isinstance(collection, MongitaCollection) and len(changed) == 1
            and not staff_changed and isinstance(before.get("student_ids", []), list)):
        index = changed[0]
        original = before["members"][index]
        if original.get("id") in (None, "", uid) or original["id"] not in before.get("student_ids", []):
            field = f"members.{index}"
            guard = {"_id": before["_id"], "deleted_at": None, field: {"$eq": original}}
            result = collection.update_one(guard, {
                "$set": {field: course["members"][index]}, "$addToSet": {"student_ids": uid},
            })
            return bool(result.matched_count)

    # Staff aliases, legacy student lists and local Mongita need a full rebuild.
    _set_course_member_lists(course)
    return save_course_changes(collection, before, course)


def reconcile_course_members_for_user(courses_collection, user_record: dict[str, Any]) -> int:
    user_email = normalize_str(user_record.get("email")).lower()
    user_id = normalize_str(user_record.get("id"))
    first_name = normalize_str(user_record.get("first_name"))
    last_name = normalize_str(user_record.get("last_name"))
    display_name = f"{first_name} {last_name}".strip() or None

    if not user_email or not user_id:
        return 0

    updated_courses = 0
    keys = courses_collection.database["api_keys"]
    options = {} if isinstance(keys, MongitaCollection) else {"projection": {"course_id": 1}}
    pending = keys.find({"owner_id": user_email, "owner_type": "person"}, **options)
    pending_courses = {row.get("course_id") for row in pending if is_integer(row.get("course_id"))}
    for course in matching_courses(courses_collection, user_id, user_email):
        if course.get("deleted_at") or not is_integer(course.get("id")):
            continue
        try:
            for attempt in range(3):
                if attempt:
                    course = courses_collection.find_one({"_id": course["_id"]})
                    if not course or course.get("deleted_at"):
                        break
                before = deepcopy(course)
                if not _link_course_identity(course, user_email, user_id, display_name):
                    break
                if _save_identity(courses_collection, before, course, user_id):
                    updated_courses += 1
                    break
            else:
                raise RosterBusy()
            if (course and not course.get("deleted_at") and course["id"] in pending_courses
                    and course_is_visible_to_requester(course, user_id, False)):
                reconcile_person_keys(keys, user_email, user_id, course_id=course["id"])
        except KeyConflict:
            # Never merge ambiguous accounts or block unrelated classes at login.
            logging.getLogger(__name__).warning("identity.conflict course_id=%s", course["id"])
    return updated_courses


def _link_course_identity(course, user_email, user_id, display_name):
    members = course.get("members", [])
    changed = False
    instructor = normalize_str(course.get("instructor_id")).lower()
    if instructor == user_email or (not instructor and course.get("instructor_email") == user_email):
        if course.get("instructor_email") not in (None, "", user_email):
            raise KeyConflict()
        course.update(instructor_id=user_id, instructor_email=user_email)
        if display_name:
            course["instructor"] = display_name
        changed = True
    tas = list(course.get("ta_ids", []))
    emails = list(course.get("ta_emails", []))
    if user_email in tas or (user_email in emails and user_id not in tas):
        if user_email in tas:
            index = tas.index(user_email)
            if index < len(emails) and emails[index] != user_email:
                raise KeyConflict()
            tas[index] = user_id
        elif emails.index(user_email) == len(tas):
            tas.append(user_id)
        else:
            raise KeyConflict()
        if user_email not in emails:
            emails.append(user_email)
        course.update(ta_ids=tas, ta_emails=emails)
        changed = True
    for member in members:
        if not isinstance(member, dict):
            continue

        member_email = _member_email(member)
        member_id = normalize_str(member.get("id"))
        matches_user = member_email == user_email or (user_id and member_id == user_id)
        if not matches_user:
            continue
        if member_id not in ("", user_id, user_email) or member_email not in ("", user_email):
            raise KeyConflict()

        if normalize_str(member.get("email")).lower() != user_email:
            member["email"] = user_email
            changed = True
        if user_id and member_id != user_id:
            member["id"] = user_id
            changed = True
        if display_name and normalize_str(member.get("name")) != display_name:
            member["name"] = display_name
            changed = True

    return changed


def reconcile_person_keys(keys, email, uid, *, course_id):
    """Link pending handouts without replacing another slot or changing its hash."""
    if not email or not uid or email == uid:
        return
    pending = {"owner_id": email, "owner_type": "person", "course_id": course_id}
    for row in keys.find(pending):
        query = dict(pending, owner_id=uid, slot_index=row.get("slot_index"))
        if keys.find_one(query):
            if row.get("deleted_at") or row.get("revoked_at"):
                # Preserve historical rows and their audits without replacing a current slot.
                continue
            if (keys.find_one({"_id": row["_id"]}) or {}).get("owner_id") != uid:
                raise KeyConflict()
            continue
        try:
            save_key(keys, row, {"owner_id": uid})
        except (DuplicateKeyError, KeyConflict) as error:
            if (keys.find_one({"_id": row["_id"]}) or {}).get("owner_id") != uid:
                raise KeyConflict() from error


def remove_course_member(course: dict[str, Any], member_id: str, requester_is_admin: bool) -> dict[str, Any]:
    normalized_member_id = normalize_str(member_id)
    if not normalized_member_id:
        raise ValueError("id must be valid.")

    removed_member = next(
        (
            member
            for member in course.get("members", [])
            if isinstance(member, dict) and _member_matches_identifier(member, normalized_member_id)
        ),
        None,
    )

    course["members"] = [
        member
        for member in course.get("members", [])
        if not (isinstance(member, dict) and _member_matches_identifier(member, normalized_member_id))
    ]

    removed_member_email = _member_email(removed_member) if isinstance(removed_member, dict) else ""

    aliases = {normalized_member_id.lower(), removed_member_email}
    if removed_member:
        aliases.add(_member_identifier(removed_member))
    for group in course.get("groups", []):
        if not isinstance(group, dict):
            continue
        member_ids = [
            group_member_id
            for group_member_id in group.get("memberIds", [])
            if normalize_str(group_member_id).lower() not in aliases
        ]
        if len(member_ids) != len(group.get("memberIds", [])):
            group["key_revision"] = group.get("key_revision", 0) + 1
        group["memberIds"] = member_ids

    _set_course_member_lists(course)
    return course


def validate_group_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise ValueError("Group name must contain 1 to 120 characters.")
    return name.strip()


def create_course_group(course: dict[str, Any], name: str) -> dict[str, Any]:
    group_name = validate_group_name(name)
    # Identity is independent of the name and never recycled after deletion.
    # Old keys must not become valid for a new group with the same display name.
    group_id = f"group-{uuid4().hex}"
    key_limit = course.get("instructor_handout_limit")
    if not is_integer(key_limit) or key_limit < 0:
        key_limit = 2

    course.setdefault("groups", [])
    course["groups"].append({
        "id": group_id, "name": group_name, "memberIds": [],
        "key_limit": min(1, key_limit),
        "self_join_enabled": False, "max_members": None, "is_active": True,
    })
    return course


def update_course_member_key_limit(course: dict[str, Any], member_id: str, key_limit: int) -> dict[str, Any]:
    normalized_member_id = normalize_str(member_id)
    if not normalized_member_id:
        raise ValueError("member id is required.")
    if not is_integer(key_limit) or key_limit < 0:
        raise ValueError("key_limit must be an integer >= 0.")

    student_key_limit = course.get("instructor_handout_limit")
    if not is_integer(student_key_limit) or student_key_limit < 0:
        student_key_limit = 2
    if key_limit > student_key_limit:
        raise ValueError("key_limit cannot exceed instructor_handout_limit.")

    updated = False
    for member in course.get("members", []):
        if isinstance(member, dict) and _member_matches_identifier(member, normalized_member_id):
            member["key_limit"] = key_limit
            updated = True
            break
    if not updated:
        raise ValueError("Member not found.")

    _set_course_member_lists(course)
    return course


def update_course_instructor_handout_limit(course: dict[str, Any], handout_limit: int) -> dict[str, Any]:
    if not is_integer(handout_limit) or handout_limit < 0:
        raise ValueError("instructor_handout_limit must be an integer >= 0.")

    course["instructor_handout_limit"] = handout_limit
    for member in course.get("members", []):
        if not isinstance(member, dict):
            continue
        current_limit = member.get("key_limit")
        if not is_integer(current_limit) or current_limit < 0:
            current_limit = 1
        member["key_limit"] = min(current_limit, handout_limit)
    for group in course.get("groups", []):
        if not isinstance(group, dict):
            continue
        current_limit = group.get("key_limit")
        if not is_integer(current_limit) or current_limit < 0:
            current_limit = 1
        group["key_limit"] = min(current_limit, handout_limit)
    _set_course_member_lists(course)
    return course


def update_course_instructor_key_limit(course: dict[str, Any], key_limit: int) -> dict[str, Any]:
    if not is_integer(key_limit) or key_limit < 0:
        raise ValueError("instructor_key_limit must be an integer >= 0.")

    course["instructor_key_limit"] = key_limit
    _set_course_member_lists(course)
    return course


def update_course_group_key_limit(course: dict[str, Any], group_id: str, key_limit: int) -> dict[str, Any]:
    normalized_group_id = normalize_str(group_id)
    if not normalized_group_id:
        raise ValueError("groupId is required.")
    if not is_integer(key_limit) or key_limit < 0:
        raise ValueError("key_limit must be an integer >= 0.")

    student_key_limit = course.get("instructor_handout_limit")
    if not is_integer(student_key_limit) or student_key_limit < 0:
        student_key_limit = 2
    if key_limit > student_key_limit:
        raise ValueError("key_limit cannot exceed instructor_handout_limit.")

    target_group = next(
        (group for group in course.get("groups", []) if isinstance(group, dict) and normalize_str(group.get("id")) == normalized_group_id),
        None,
    )
    if not target_group:
        raise ValueError("Group not found.")

    target_group["key_limit"] = key_limit
    return course


def add_group_members(course: dict[str, Any], group_id: str, member_ids: Any) -> dict[str, Any]:
    """Validate the entire selection before adding canonical roster emails."""
    normalized_group_id = normalize_str(group_id)
    if not normalized_group_id:
        raise ValueError("groupId is required.")
    if not isinstance(member_ids, list) or not member_ids:
        raise ValueError("Select at least one student.")
    if any(not isinstance(value, str) or not value.strip() for value in member_ids):
        raise ValueError("memberIds must be a list of non-empty student identifiers.")

    group = next(
        (group for group in course.get("groups", [])
         if isinstance(group, dict) and normalize_str(group.get("id")) == normalized_group_id),
        None,
    )
    if not group:
        raise ValueError("Group not found.")

    students_by_identifier: dict[str, str] = {}
    for member in course.get("members", []):
        if not isinstance(member, dict):
            continue
        email = _member_email(member)
        aliases = {_member_identifier(member), email} - {""}
        if not email or any(can_manage_people(course, alias, False) for alias in aliases):
            continue
        for alias in aliases:
            students_by_identifier[alias] = email

    selected_emails: list[str] = []
    for identifier in _normalize_identifier_list(member_ids):
        email = students_by_identifier.get(identifier)
        if not email:
            raise ValueError(
                "Every selected student must still be on this course's student roster. "
                "Refresh the roster and try again."
            )
        if email not in selected_emails:
            selected_emails.append(email)

    existing_ids = list(group.get("memberIds", []))
    existing_emails = {
        students_by_identifier.get(identifier, identifier)
        for identifier in _normalize_identifier_list(existing_ids)
    }
    added_emails = [email for email in selected_emails if email not in existing_emails]
    limit = group.get("max_members")
    if added_emails and is_integer(limit) and len(existing_emails) + len(added_emails) > limit:
        raise ValueError("This selection exceeds the group's size limit. Choose fewer students or increase the limit.")
    group["memberIds"] = existing_ids + added_emails
    return {
        "group": group,
        "added_member_ids": added_emails,
        "added_count": len(added_emails),
        "already_member_count": len(selected_emails) - len(added_emails),
    }


def update_group_join_settings(course: dict[str, Any], group_id: str, enabled: Any, max_members: Any) -> dict[str, Any]:
    validate_group_join_settings(enabled, max_members)
    group = next((group for group in course.get("groups", []) if group.get("id") == group_id), None)
    if group is None:
        raise ValueError("Group not found.")
    if max_members is not None and len(_normalize_identifier_list(group.get("memberIds", []))) > max_members:
        raise ValueError("Group size limit cannot be smaller than its current membership.")
    group["self_join_enabled"] = enabled
    group["max_members"] = max_members
    return group


def remove_group_member(course: dict[str, Any], group_id: str, member_id: str) -> dict[str, Any]:
    normalized_group_id = normalize_str(group_id)
    normalized_member_id = normalize_str(member_id).lower()
    if not normalized_group_id:
        raise ValueError("groupId is required.")
    if not normalized_member_id:
        raise ValueError("id must be valid.")

    group = next((group for group in course.get("groups", []) if isinstance(group, dict) and normalize_str(group.get("id")) == normalized_group_id), None)
    if not group:
        raise ValueError("Group not found.")

    target_member = next(
        (
            member
            for member in course.get("members", [])
            if isinstance(member, dict) and _member_matches_identifier(member, normalized_member_id)
        ),
        None,
    )
    target_email = _member_email(target_member) if isinstance(target_member, dict) else normalized_member_id
    target_aliases = {normalized_member_id, target_email}
    if target_member:
        target_aliases.add(_member_identifier(target_member))

    previous = group.get("memberIds", [])
    group["memberIds"] = [
        group_member_id
        for group_member_id in group.get("memberIds", [])
        if normalize_str(group_member_id).lower() not in target_aliases
    ]
    if previous != group["memberIds"]:
        group["key_revision"] = group.get("key_revision", 0) + 1
    return course


class KeyConflict(Exception):
    """A competing writer changed this slot after policy/cooldown validation."""


def key_guard(row):
    return {"_id": row["_id"], **{field: {"$eq": row.get(field)} for field in (
        "hash", "owner_id", "is_active", "disabled_reason", "deleted_at",
        "owner_revision", "account_revision", "issue_pending", "credential_id", "revoked_at", "_pending_audit_events",
    )}}


def save_key(collection, before, changes):
    if not collection.update_one(key_guard(before), {"$set": changes}).matched_count:
        raise KeyConflict()


def regenerate_course_api_key(
    course: dict[str, Any],
    api_keys_collection,
    requester_identifier: str,
    ownership: dict[str, Any] | None = None,
    *, expected=None, account_revision=0, issue_pending=False,
) -> dict[str, Any]:
    course_numeric_id = course.get("id")
    if not is_integer(course_numeric_id) or course_numeric_id <= 0:
        raise ValueError("Numeric course ID required for API key management.")

    normalized_requester = normalize_str(requester_identifier).lower()
    ownership_payload = ownership if isinstance(ownership, dict) else {}
    owner_type = normalize_str(ownership_payload.get("owner_type") or ownership_payload.get("subject_type")).lower() or "person"
    if owner_type not in {"person", "group"}:
        raise ValueError("owner_type must be either 'person' or 'group'.")

    owner_id = normalize_str(ownership_payload.get("owner_id") or ownership_payload.get("subject_id")).lower()
    key_name = normalize_str(ownership_payload.get("key_name") or ownership_payload.get("name") or "key-1")
    key_name = key_name[:64].strip() or "key-1"
    slot_index_raw = ownership_payload.get("slot_index")
    try:
        slot_index = int(slot_index_raw)
    except (TypeError, ValueError):
        slot_index = 0
    if slot_index < 1:
        slot_index = 1
    if owner_type == "group":
        if not owner_id:
            raise ValueError("group owner requires owner_id.")
    else:
        owner_id = owner_id or normalized_requester

    generated_key, generated_hash = generate_api_key_pair()

    created_by = normalize_str(ownership_payload.get("group_created_by") or ownership_payload.get("created_by")).lower()
    if not created_by and owner_type == "group":
        created_by = normalized_requester

    key_doc = {
        "owner_type": owner_type,
        "owner_id": owner_id,
        "group_created_by": created_by or None,
        "key_name": key_name,
        "course_id": course_numeric_id,
        "hash": generated_hash,
        "is_active": True,
        "expire": None,
        "created": datetime.now(timezone.utc).isoformat(),
    }

    key_doc.update(
        account_revision=account_revision, issue_pending=issue_pending,
        slot_index=slot_index, key_id=(expected or {}).get("key_id") or generate_api_key_id(),
        credential_id=uuid4().hex, owner_revision=owner_revision(course, owner_type, owner_id),
        deleted_at=None, revoked_at=None, disabled_reason=None, expires_at=None,
    )
    if expected is None:
        try:
            api_keys_collection.insert_one(key_doc)
        except DuplicateKeyError as exc:
            raise KeyConflict() from exc
    else:
        save_key(api_keys_collection, expected, key_doc)

    return {
        "api_key": generated_key,
        "key_id": key_doc["key_id"],
        "owner_type": key_doc["owner_type"],
        "owner_id": key_doc["owner_id"],
        "group_created_by": key_doc["group_created_by"],
        "key_name": key_doc["key_name"],
        "slot_index": key_doc.get("slot_index"),
        "course_id": key_doc["course_id"],
        "created": key_doc["created"],
    }


def set_course_api_key_active_state(
    course: dict[str, Any],
    api_keys_collection,
    owner_type: str,
    owner_id: str,
    key_name: str,
    slot_index: int,
    is_active: bool,
    *, event=None, account_revision=0,
) -> dict[str, Any]:
    normalized_owner_type = normalize_str(owner_type).lower() or "person"
    if normalized_owner_type not in {"person", "group"}:
        raise ValueError("owner_type must be either 'person' or 'group'.")

    normalized_owner_id = normalize_str(owner_id).lower()
    if not normalized_owner_id:
        raise ValueError("owner_id is required.")

    if not is_integer(slot_index) or slot_index < 1:
        raise ValueError("Invalid slot.")
    if not isinstance(is_active, bool):
        raise ValueError("is_active must be a boolean.")

    if not is_integer(course.get("id")) or course["id"] <= 0:
        raise ValueError("Numeric course ID required for API key management.")
    lookup_filter = {
        "course_id": course["id"], "owner_type": normalized_owner_type,
        "owner_id": normalized_owner_id, "slot_index": slot_index,
    }
    target_key = api_keys_collection.find_one(lookup_filter)
    if target_key is None:
        raise ValueError("API key not found.")

    if target_key.get("issue_pending"):
        raise KeyConflict()
    if is_active and target_key.get("owner_revision", 0) != owner_revision(course, normalized_owner_type, normalized_owner_id):
        raise ValueError("Obsolete credential.")
    if target_key.get("deleted_at") or target_key.get("revoked_at"):
        raise ValueError("Deleted credential.")
    updated_key = dict(target_key, is_active=is_active, disabled_reason=None if is_active else "manual")
    if is_active:
        updated_key["account_revision"] = account_revision
    if event:
        from backend.route_handlers.audit import stage_course_audit
        event["meta"]["changes"]["is_active"] = {"before": target_key.get("is_active", True), "after": is_active}
        stage_course_audit(target_key, updated_key, [event])
    save_key(api_keys_collection, target_key, {k: v for k, v in updated_key.items() if k != "_id"})
    return updated_key
