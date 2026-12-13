from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from flask import current_app, jsonify, request
from mongita.collection import Collection as MongitaCollection
from rocky_common.course_ids import reserve_course_id
from rocky_common.course_keys import owner_revision, key_slot, key_is_active, is_integer
from backend.api_key_generator import hash_api_key
from backend.course_actions import (
    key_guard, save_key, KeyConflict, reconcile_person_keys, matching_courses, load_accounts,
    save_course_changes, update_group_join_settings, update_course_group_key_limit,
    validate_group_name,
)
from backend.route_handlers.audit import (
    AuditBacklogFull, PENDING_COURSE_AUDIT, build_audit_event,
    flush_course_audit, stage_course_audit, flush_audit, audited_update,
)


def _course_write_conflict():
    return jsonify({"error": "The course changed while saving. Refresh the course and try again."}), 409


def _group_course_record(deps, course_id):
    course = deps["get_course_record"](deps["courses"], course_id)
    if course and course.get(PENDING_COURSE_AUDIT):
        flush_course_audit(deps, course["_id"])
        course = deps["get_course_record"](deps["courses"], course_id)
    return course


def _course_summaries(deps, visible):
    """Only enrich authorized courses. Batch the key and account reads across courses."""
    normalize = deps["normalize_str"]
    by_course = {c["id"]: [] for c in visible if is_integer(c.get("id")) and c["id"] > 0}
    identifiers = {
        normalize(member.get(field)).lower()
        for course in visible for member in course.get("members", [])
        if isinstance(member, dict) and not normalize(member.get("name"))
        for field in ("id", "email")
    }
    if by_course:
        keys = deps["api_keys"]
        query = {"course_id": {"$in": list(by_course)}}
        options = {} if isinstance(keys, MongitaCollection) else {
            "projection": {PENDING_COURSE_AUDIT: 0},
        }
        for key in keys.find(query, **options):
            if not normalize(key.get("hash")) or key.get("deleted_at") or key.get("revoked_at"):
                continue
            by_course[key["course_id"]].append(key)
            if normalize(key.get("owner_type")).lower() in ("", "person"):
                identifiers.add(normalize(key.get("owner_id")).lower())

    by_id, by_email = load_accounts(deps["users"], identifiers)
    accounts = {**by_email, **by_id}  # Same ID-first precedence as key_is_active.
    result = []
    for course in visible:
        named = _with_resolved_member_names(deps["_serialize_value"](course), by_id, by_email, normalize)
        result.append(deps["_attach_course_key_state"](named, by_course.get(course.get("id"), []), accounts))
    return result


def _resolve_user_display_name(user: dict[str, Any], normalize_str) -> str:
    if not isinstance(user, dict):
        return ""
    first_name = normalize_str(user.get("first_name"))
    last_name = normalize_str(user.get("last_name"))
    full_name = " ".join(part for part in [first_name, last_name] if part).strip()
    if full_name:
        return full_name
    fallback_name = normalize_str(user.get("name"))
    if fallback_name:
        return fallback_name
    return ""


def _with_resolved_member_names(course: dict[str, Any], users_by_id: dict[str, dict[str, Any]], users_by_email: dict[str, dict[str, Any]], normalize_str):
    result = dict(course)
    members = course.get("members") if isinstance(course.get("members"), list) else []
    resolved_members: list[dict[str, Any]] = []

    for member in members:
        if not isinstance(member, dict):
            continue
        current_member = dict(member)
        existing_name = normalize_str(current_member.get("name"))
        if existing_name:
            resolved_members.append(current_member)
            continue

        member_id = normalize_str(current_member.get("id")).lower()
        member_email = normalize_str(current_member.get("email")).lower()
        matched_user = users_by_id.get(member_id) if member_id else None
        if matched_user is None and member_email:
            matched_user = users_by_email.get(member_email)

        resolved_name = _resolve_user_display_name(matched_user or {}, normalize_str)
        if resolved_name:
            current_member["name"] = resolved_name

        resolved_members.append(current_member)

    result["members"] = resolved_members
    return result


def _course_is_active(course: dict[str, Any]) -> bool:
    return bool(course.get("is_active", True))


def _reject_if_course_closed(course: dict[str, Any]):
    if _course_is_active(course):
        return None
    return jsonify({"error": "Course is closed. Reopen it to make changes."}), 403


def _course_member_aliases(course: dict[str, Any], member_id: str, normalize_str) -> set[str]:
    """Return every stored identifier that refers to one course member."""

    normalized_target = normalize_str(member_id).lower()
    aliases = {normalized_target} if normalized_target else set()
    for member in course.get("members", []):
        if not isinstance(member, dict):
            continue
        member_aliases = {
            normalize_str(member.get("id")).lower(),
            normalize_str(member.get("email")).lower(),
        }
        member_aliases.discard("")
        if normalized_target in member_aliases:
            aliases.update(member_aliases)
    return aliases


def _revoke_course_owner_keys(
    course: dict[str, Any],
    api_keys_collection,
    owner_type: str,
    owner_ids: set[str],
    normalize_str,
) -> int:
    """Irreversibly revoke matching course keys while retaining their audit records."""

    normalized_owner_ids = {
        normalize_str(owner_id).lower()
        for owner_id in owner_ids
        if normalize_str(owner_id)
    }
    if not normalized_owner_ids:
        return 0

    lookup: dict[str, Any] = {
        "owner_type": normalize_str(owner_type).lower(),
        "owner_id": {"$in": sorted(normalized_owner_ids)},
    }
    if not is_integer(course.get("id")):
        return 0
    lookup["course_id"] = course["id"]

    revoked_at = datetime.now(timezone.utc).isoformat()
    revoked_count = 0
    for key_entry in api_keys_collection.find(lookup):
        if not isinstance(key_entry, dict):
            continue
        if not key_entry.get("hash") and key_entry.get("deleted_at"):
            continue
        if key_entry.get("owner_revision", 0) != owner_revision(course, owner_type, key_entry["owner_id"]):
            continue
        revoked_count += api_keys_collection.update_one(key_guard(key_entry), {"$set": {
            "hash": "", "is_active": False, "disabled_reason": "membership", "deleted_at": revoked_at,
        }}).modified_count
    return revoked_count




def _cleanup_keys(course, api_keys, kind, aliases, normalize):
    # Revocation already committed with the roster. Never affect a newer issue.
    try:
        _revoke_course_owner_keys(course, api_keys, kind, aliases, normalize)
    except Exception as error:
        current_app.logger.warning("key.cleanup_pending error_type=%s", type(error).__name__)


def _key_target(data, *, explicit=False):
    """Accept either naming convention but never silently choose between owners."""
    types = [data[k] for k in ("ownerType", "owner_type") if k in data]
    ids = [data[k] for k in ("ownerId", "owner_id", "groupId", "group_id") if k in data]
    if any(not isinstance(v, str) or not v.strip() for v in types + ids):
        return None
    if explicit and not (types and ids):
        return None
    kinds = {v.strip().lower() for v in types} or {"person"}
    owners = {v.strip().lower() for v in ids}
    if len(kinds) != 1 or len(owners) > 1 or not kinds <= {"person", "group"}:
        return None
    kind = kinds.pop()
    if kind != "group" and ("groupId" in data or "group_id" in data):
        return None
    return kind, next(iter(owners), "")


def _slot(data, default=None):
    values = [data[k] for k in ("slotIndex", "slot_index") if k in data]
    if not values:
        return default
    return values[0] if all(is_integer(v) and 0 < v <= 2**31 and v == values[0] for v in values) else None


def create_course(deps: dict[str, Any]):
    require_admin = deps["require_admin"]
    validate_course_payload = deps["validate_course_payload"]
    courses = deps["courses"]
    users = deps["users"]
    apply_course_metadata_patch = deps["apply_course_metadata_patch"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    cleaned, error = validate_course_payload(request.get_json(silent=True))
    if error:
        return _bad_request(error)

    try:
        initial_members = cleaned.pop("members", [])
        deps["add_course_members"](cleaned, users, initial_members, True, creating=True)
        cleaned = apply_course_metadata_patch(
            cleaned,
            users,
            {
                "instructorId": cleaned.get("instructor_id") or "",
                "instructorEmail": cleaned.get("instructor_email") or "",
                "taIds": cleaned.get("ta_ids") or [],
            },
        )
    except ValueError as exc:
        return _bad_request("Unable to process course metadata.")

    try:
        cleaned["id"] = reserve_course_id(courses.database, cleaned.get("id"))
    except ValueError as error:
        return _bad_request(str(error))
    event = build_audit_event(
        deps,
        "course-created",
        course=cleaned,
        target_type="course",
        target_id=cleaned.get("id"),
        changes={"code": cleaned.get("code"), "name": cleaned.get("name"), "semester": cleaned.get("semester")},
    )
    stage_course_audit({}, cleaned, [event])
    cleaned["_id"] = courses.insert_one(cleaned).inserted_id
    flush_course_audit(deps, cleaned["_id"])
    return jsonify(_serialize_value(cleaned)), 201


def get_courses(deps: dict[str, Any]):
    email, is_admin = deps["require_requester_identity"]()
    if email is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    requester = deps["_resolve_requester_user_id"](email) or email
    courses = deps["courses"]
    candidates = courses.find({}) if is_admin else matching_courses(courses, requester, requester.lower())
    visible = deps["filter_visible_courses"](
        [course for course in candidates if not course.get("deleted_at")], requester, is_admin,
    )
    return jsonify(_course_summaries(deps, visible))


def get_course(deps: dict[str, Any], course_id: str):
    email, is_admin = deps["require_requester_identity"]()
    if email is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    requester = deps["_resolve_requester_user_id"](email) or email
    course = deps["get_course_record"](deps["courses"], course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404
    visible = deps["filter_visible_courses"]([course], requester, is_admin)
    if not visible:
        return jsonify({"error": "Not found"}), 404
    return jsonify(_course_summaries(deps, visible)[0])


def patch_course_metadata(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    can_manage_metadata = deps["can_manage_metadata"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    users = deps["users"]
    apply_course_metadata_patch = deps["apply_course_metadata_patch"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    _, is_admin = identity
    if not can_manage_metadata(is_admin):
        return jsonify({"error": "Admin access is required."}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _bad_request("Request body must be a non-empty JSON object.")

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    try:
        updated = apply_course_metadata_patch(deepcopy(course), users, data)
    except ValueError as exc:
        return _bad_request("Unable to update course metadata.")

    event = build_audit_event(
        deps,
        "course-metadata-updated",
        course=updated,
        target_type="course",
        target_id=updated.get("id"),
        changes={key: {"before": course.get(key), "after": updated.get(key)}
                 for key in ("instructor_id", "instructor_email", "ta_ids", "ta_emails",
                             "name", "code", "semester", "color")
                 if course.get(key) != updated.get(key)},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def update_course_status_route(deps: dict[str, Any], course_id: str):
    require_admin = deps["require_admin"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data.keys()) != {"is_active"}:
        return _bad_request("Only is_active may be updated through this endpoint.")
    if not isinstance(data.get("is_active"), bool):
        return _bad_request("is_active must be a boolean.")

    updated = {**deepcopy(course), "is_active": data["is_active"]}
    event = build_audit_event(
        deps,
        "course-status-updated",
        course=updated,
        target_type="course",
        target_id=updated.get("id"),
        changes={"is_active": {"before": course.get("is_active", True), "after": data["is_active"]}},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def delete_course(deps: dict[str, Any], course_id: str):
    require_admin = deps["require_admin"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_keys = deps["api_keys"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    if not flush_course_audit(deps, course["_id"]):
        raise AuditBacklogFull("Deliver membership audit events before deleting the course.")
    course = get_course_record(courses, course_id)
    if not course or course.get(PENDING_COURSE_AUDIT):
        return _course_write_conflict()
    # The inactive tombstone is the commit point. Never erase pending key events.
    keys = deps["_iter_course_api_keys"](course)
    active_count = sum(bool(key.get("hash")) and key_is_active(key, users=deps["users"], course=course)
                       for key in keys)
    event = build_audit_event(deps, "course-deleted", course=course, target_type="course",
        target_id=course["id"], changes={"code": course.get("code"), "name": course.get("name"),
                                        "keys_invalidated": active_count})
    updated = dict(course, is_active=False, deleted_at=datetime.now(timezone.utc).isoformat())
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    try:
        if flush_course_audit(deps, course["_id"]):
            courses.delete_many({"_id": course["_id"], "deleted_at": updated["deleted_at"],
                                 PENDING_COURSE_AUDIT: {"$eq": []}})
        for key in keys:
            if not key.get(PENDING_COURSE_AUDIT):
                api_keys.delete_many(key_guard(key))
    except Exception as error:
        # The tombstone already prevents access; a retry would report a misleading 404.
        current_app.logger.warning("course.cleanup_pending error_type=%s", type(error).__name__)
    return jsonify({"message": "Course deleted"})


def add_course_members_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    users = deps["users"]
    can_manage_people = deps["can_manage_people"]
    add_course_members = deps["add_course_members"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    data = request.get_json(silent=True)
    if data is None:
        return _bad_request("Request body is required.")

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    members_payload = data.get("members") if isinstance(data, dict) else data
    if isinstance(members_payload, dict):
        members_payload = [members_payload]

    try:
        updated = add_course_members(deepcopy(course), users, members_payload, is_admin)
    except ValueError as exc:
        return _bad_request("Unable to add course members.")

    normalize_str = deps["normalize_str"]
    # Filling in a display name or linking an existing enrollment is not an addition.
    old_aliases = {normalize_str(m.get(field)).lower() for m in course.get("members", [])
                   for field in ("email", "id") if m.get(field)}
    changed = [m.get("id") or m.get("email") for m in updated["members"]
               if not any(normalize_str(m.get(field)).lower() in old_aliases for field in ("email", "id"))]
    events = [
        build_audit_event(deps, "course-members-added", course=updated, target_type="course-members",
                          target_id=course["id"], changes={"members": changed[i:i + 100]})
        for i in range(0, len(changed), 100)
    ]
    stage_course_audit(course, updated, events)
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def remove_course_member_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_keys = deps["api_keys"]
    can_manage_people = deps["can_manage_people"]
    remove_course_member = deps["remove_course_member"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    target_member_id = normalize_str(data.get("id") or data.get("memberId") or data.get("member_id"))
    if not target_member_id:
        return _bad_request("id is required.")

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    member_aliases = _course_member_aliases(course, target_member_id, normalize_str)
    affected_group_ids = {
        normalize_str(group.get("id")).lower()
        for group in course.get("groups", [])
        if isinstance(group, dict)
        and not member_aliases.isdisjoint(
            {
                normalize_str(group_member_id).lower()
                for group_member_id in group.get("memberIds", [])
            }
        )
        and normalize_str(group.get("id"))
    }

    try:
        updated = remove_course_member(deepcopy(course), target_member_id, is_admin)
    except ValueError as exc:
        return _bad_request("Unable to remove course member.")

    if len(updated["members"]) == len(course.get("members", [])):
        return jsonify(_serialize_value(course))
    event = build_audit_event(
        deps, "course-member-removed", course=updated, target_type="course-member",
        target_id=target_member_id, changes={"affected_groups": sorted(affected_group_ids)},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    _cleanup_keys(course, api_keys, "person", member_aliases, normalize_str)
    for group_id in affected_group_ids:
        _cleanup_keys(course, api_keys, "group", {group_id}, normalize_str)
    return jsonify(_serialize_value(updated))


def create_course_group_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    can_manage_people = deps["can_manage_people"]
    create_course_group = deps["create_course_group"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    course = _group_course_record(deps, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    try:
        updated = create_course_group(deepcopy(course), data.get("name", ""))
    except ValueError as exc:
        return _bad_request(str(exc))

    created_group = updated.get("groups", [])[-1] if updated.get("groups") else {}
    event = build_audit_event(
        deps,
        "course-group-created",
        course=updated,
        target_type="group",
        target_id=created_group.get("id"),
        changes={"name": created_group.get("name")},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def manage_course_group_route(deps: dict[str, Any], course_id: str, group_id: str):
    """One atomic edit for group settings; deletion never removes course enrollment/history."""
    identity = deps["require_requester_identity"]()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = deps["_resolve_requester_user_id"](email)
    course = _group_course_record(deps, course_id)
    if not course:
        return jsonify({"error": "Course not found."}), 404
    if not any(deps["can_manage_people"](course, alias, is_admin) for alias in (requester_id, email)):
        return jsonify({"error": "Instructor, teaching assistant, or admin access is required."}), 403
    closed = _reject_if_course_closed(course)
    if closed is not None:
        return closed
    updated = deepcopy(course)
    group = next((g for g in updated.get("groups", []) if g.get("id") == group_id), None)
    if group is None:
        return jsonify({"error": "Group not found. Refresh groups and try again."}), 404
    deleting = request.method == "DELETE"
    if deleting:
        updated["groups"] = [g for g in updated["groups"] if g["id"] != group_id]
        changes = {"name": group.get("name"), "member_count": len(group.get("memberIds", []))}
    else:
        data = request.get_json(silent=True)
        allowed = {"name", "self_join_enabled", "max_members", "key_limit", "is_active"}
        if not isinstance(data, dict) or not data or set(data) - allowed:
            return deps["_bad_request"]("Provide only name, self_join_enabled, max_members, key_limit, or is_active.")
        before_group = deepcopy(group)
        try:
            if "name" in data:
                group["name"] = validate_group_name(data["name"])
            if "is_active" in data:
                if type(data["is_active"]) is not bool:
                    raise ValueError("is_active must be a boolean.")
                group["is_active"] = data["is_active"]
            if "self_join_enabled" in data or "max_members" in data:
                update_group_join_settings(updated, group_id,
                    data.get("self_join_enabled", group.get("self_join_enabled", False)),
                    data.get("max_members", group.get("max_members")))
            if "key_limit" in data:
                if not is_integer(data["key_limit"]):
                    raise ValueError("key_limit must be a whole number.")
                update_course_group_key_limit(updated, group_id, data["key_limit"])
        except ValueError as exc:
            return deps["_bad_request"](str(exc))
        changes = {key: group[key] for key in data if group[key] != before_group.get(key)}
    events = [build_audit_event(
        deps, "course-group-deleted" if deleting else "course-group-updated", course=updated,
        target_type="group", target_id=group_id, changes=changes,
    )] if changes else []
    stage_course_audit(course, updated, events)
    if not save_course_changes(deps["courses"], course, updated):
        return _course_write_conflict()
    if deleting:
        # Authorization already fails closed on a missing group, including keys
        # generated by an in-flight request. IDs are never reused. Hash cleanup
        # is supplementary, not the security boundary or a reason to undo deletion.
        try:
            _revoke_course_owner_keys(course, deps["api_keys"], "group", {group_id}, deps["normalize_str"])
        except Exception:
            current_app.logger.exception("Deleted group key cleanup failed; keys remain denied by course policy")
    flush_course_audit(deps, course["_id"])
    return jsonify({"deleted": True, "group_id": group_id} if deleting else deps["_serialize_value"]({"group": group}))


def add_group_members_route(deps: dict[str, Any], course_id: str, group_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    courses = deps["courses"]
    can_manage_people = deps["can_manage_people"]
    add_group_members = deps["add_group_members"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    course = _group_course_record(deps, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    if not any(
        normalize_str(group.get("id")) == group_id
        for group in course.get("groups", []) if isinstance(group, dict)
    ):
        return jsonify({"error": "Group not found. Refresh the course and try again."}), 404

    updated = deepcopy(course)
    try:
        result = add_group_members(updated, group_id, data.get("memberIds"))
    except ValueError as exc:
        return _bad_request(str(exc))

    # Audit lists are limited to 100 entries. Chunk large classes so every
    # newly assigned email is recorded, not silently truncated.
    events = []
    for offset in range(0, result["added_count"], 100):
        added_ids = result["added_member_ids"][offset:offset + 100]
        events.append(build_audit_event(
            deps,
            "course-group-members-added",
            course=updated,
            target_type="group",
            target_id=group_id,
            changes={"member_ids": added_ids, "added_count": len(added_ids)},
        ))
    stage_course_audit(course, updated, events)
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(result))


def update_group_join_settings_route(deps: dict[str, Any], course_id: str, group_id: str):
    identity = deps["require_requester_identity"]()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = deps["_resolve_requester_user_id"](email)
    courses = deps["courses"]
    course = _group_course_record(deps, course_id)
    if not course:
        return jsonify({"error": "Course not found."}), 404
    if not any(deps["can_manage_people"](course, alias, is_admin) for alias in (requester_id, email)):
        return jsonify({"error": "Instructor, teaching assistant, or admin access is required."}), 403
    closed = _reject_if_course_closed(course)
    if closed is not None:
        return closed
    if not any(group.get("id") == group_id for group in course.get("groups", [])):
        return jsonify({"error": "Group not found."}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"self_join_enabled", "max_members"}:
        return deps["_bad_request"]("Provide self_join_enabled and max_members only.")
    updated = deepcopy(course)
    try:
        group = update_group_join_settings(updated, group_id, data["self_join_enabled"], data["max_members"])
    except ValueError as exc:
        return deps["_bad_request"](str(exc))
    event = build_audit_event(
        deps, "course-group-join-settings-updated", course=updated,
        target_type="group", target_id=group_id, changes=data,
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(deps["_serialize_value"]({"group": group}))


def join_course_group_route(deps: dict[str, Any], course_id: str, group_id: str):
    identity = deps["require_requester_identity"]()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    # Never accept an identity from the request body. The trusted session is
    # the only source, including for pending roster entries matched by email.
    data = request.get_json(silent=True)
    if data != {}:
        return deps["_bad_request"]("Send an empty JSON object to join as yourself.")
    user = deps["users"].find_one({"email": email})
    if not user or user.get("is_active", True) is False:
        return jsonify({"error": "An active student account is required."}), 403
    requester_id = deps["_resolve_requester_user_id"](email)
    courses = deps["courses"]
    normalize_str = deps["normalize_str"]

    # A few bounded retries handle classmates joining together. Re-read policy,
    # enrollment, and capacity on every attempt; never retry a stale decision.
    for _ in range(3):
        course = _group_course_record(deps, course_id)
        if not course:
            return jsonify({"error": "Course not found."}), 404
        member = next((member for member in course.get("members", [])
                       if normalize_str(member.get("email")).lower() == email), None)
        if member is None or any(deps["can_manage_people"](course, alias, is_admin) for alias in (requester_id, email)):
            return jsonify({"error": "Only students on this course's roster can join themselves."}), 403
        closed = _reject_if_course_closed(course)
        if closed is not None:
            return closed
        group = next((group for group in course.get("groups", []) if group.get("id") == group_id), None)
        if group is None:
            return jsonify({"error": "Group not found."}), 404
        aliases = _course_member_aliases(course, email, normalize_str)
        existing = {normalize_str(value).lower() for value in group.get("memberIds", [])}
        already_joined = not aliases.isdisjoint(existing)
        if not already_joined:
            if group.get("is_active", True) is not True:
                return jsonify({"error": "This group is paused. Contact your instructor."}), 403
            if group.get("self_join_enabled") is not True:
                return jsonify({"error": "This group is not open for self-joining."}), 403
            limit = group.get("max_members")
            if is_integer(limit) and len(existing) >= limit:
                return jsonify({"error": "This group is full. Choose another group or contact your instructor."}), 409

        updated = deepcopy(course)
        result = deps["add_group_members"](updated, group_id, [email])
        events = []
        if result["added_count"]:
            events.append(build_audit_event(
                deps, "course-group-self-joined", course=updated,
                target_type="group", target_id=group_id, changes={"member_id": email},
            ))
        stage_course_audit(course, updated, events)
        if not save_course_changes(courses, course, updated):
            continue
        flush_course_audit(deps, course["_id"])
        return jsonify(deps["_serialize_value"]({
            "group": result["group"], "already_member": not bool(result["added_count"]),
        }))
    return _course_write_conflict()


def remove_group_member_route(deps: dict[str, Any], course_id: str, group_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_keys = deps["api_keys"]
    can_manage_people = deps["can_manage_people"]
    remove_group_member = deps["remove_group_member"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    target_member_id = normalize_str(data.get("id") or data.get("memberId") or data.get("member_id"))
    if not target_member_id:
        return _bad_request("id is required.")

    member_aliases = _course_member_aliases(course, target_member_id, normalize_str)
    target_group = next(
        (
            group
            for group in course.get("groups", [])
            if isinstance(group, dict)
            and normalize_str(group.get("id")).lower() == normalize_str(group_id).lower()
        ),
        None,
    )
    member_was_in_group = bool(
        target_group
        and not member_aliases.isdisjoint(
            {
                normalize_str(group_member_id).lower()
                for group_member_id in target_group.get("memberIds", [])
            }
        )
    )

    try:
        updated = remove_group_member(deepcopy(course), group_id, target_member_id)
    except ValueError as exc:
        return _bad_request("Unable to remove group member.")

    event = build_audit_event(
        deps, "course-group-member-removed", course=updated, target_type="group",
        target_id=group_id, changes={"member_id": target_member_id, "removed": member_was_in_group},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    if member_was_in_group:
        _cleanup_keys(course, api_keys, "group", {normalize_str(group_id).lower()}, normalize_str)
    return jsonify(_serialize_value(updated))


def update_member_key_limit_route(deps: dict[str, Any], course_id: str, member_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    can_manage_people = deps["can_manage_people"]
    update_course_member_key_limit = deps["update_course_member_key_limit"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response
    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    instructor_identifiers = {
        normalize_str(course.get("instructor_id")).lower(),
        normalize_str(course.get("instructor_email")).lower(),
    }
    if normalize_str(member_id).lower() in instructor_identifiers:
        return jsonify({"error": "Instructor key limits are managed separately."}), 403

    target_member = next(
        (
            member
            for member in course.get("members", [])
            if isinstance(member, dict)
            and (
                normalize_str(member.get("id")) == normalize_str(member_id)
                or normalize_str(member.get("email")).lower() == normalize_str(member_id).lower()
            )
        ),
        None,
    )
    if target_member is None:
        return jsonify({"error": "Member not found."}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    key_limit = data.get("keyLimit") if "keyLimit" in data else data.get("key_limit")
    if not is_integer(key_limit) or key_limit < 0:
        return _bad_request("keyLimit must be an integer >= 0.")

    try:
        updated = update_course_member_key_limit(deepcopy(course), member_id, key_limit)
    except ValueError as exc:
        return _bad_request("keyLimit cannot exceed the course limit.")

    event = build_audit_event(
        deps,
        "course-member-key-limit-updated",
        course=updated,
        target_type="course-member",
        target_id=member_id,
        changes={"key_limit": {"before": target_member.get("key_limit", 1), "after": key_limit}},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def update_instructor_handout_limit_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    update_course_instructor_handout_limit = deps["update_course_instructor_handout_limit"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    _ = _resolve_requester_user_id(email)

    if not is_admin:
        return jsonify({"error": "Admin access is required."}), 403

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    handout_limit = (
        data.get("instructorHandoutLimit")
        if "instructorHandoutLimit" in data
        else data.get("instructor_handout_limit")
    )
    if not is_integer(handout_limit) or handout_limit < 0:
        return _bad_request("instructorHandoutLimit must be an integer >= 0.")

    try:
        updated = update_course_instructor_handout_limit(deepcopy(course), handout_limit)
    except ValueError:
        return _bad_request("Unable to update instructor handout limit.")

    event = build_audit_event(
        deps,
        "course-instructor-handout-limit-updated",
        course=updated,
        target_type="course",
        target_id=updated.get("id"),
        changes={"instructor_handout_limit": {"before": course.get("instructor_handout_limit", 2), "after": handout_limit}},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def update_instructor_key_limit_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    update_course_instructor_key_limit = deps["update_course_instructor_key_limit"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    _ = _resolve_requester_user_id(email)

    if not is_admin:
        return jsonify({"error": "Admin access is required."}), 403

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    key_limit = data.get("instructorKeyLimit") if "instructorKeyLimit" in data else data.get("instructor_key_limit")
    if not is_integer(key_limit) or key_limit < 0:
        return _bad_request("instructorKeyLimit must be an integer >= 0.")

    try:
        updated = update_course_instructor_key_limit(deepcopy(course), key_limit)
    except ValueError:
        return _bad_request("Unable to update instructor key limit.")

    event = build_audit_event(
        deps,
        "course-instructor-key-limit-updated",
        course=updated,
        target_type="course",
        target_id=updated.get("id"),
        changes={"instructor_key_limit": {"before": course.get("instructor_key_limit", 2), "after": key_limit}},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify({"message": "Instructor key limit updated successfully."})


def update_group_key_limit_route(deps: dict[str, Any], course_id: str, group_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    can_manage_people = deps["can_manage_people"]
    update_course_group_key_limit = deps["update_course_group_key_limit"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response
    if not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    key_limit = data.get("keyLimit") if "keyLimit" in data else data.get("key_limit")
    if not is_integer(key_limit) or key_limit < 0:
        return _bad_request("keyLimit must be an integer >= 0.")

    try:
        updated = update_course_group_key_limit(deepcopy(course), group_id, key_limit)
    except ValueError as exc:
        return _bad_request("Unable to update group key limit.")

    event = build_audit_event(
        deps,
        "course-group-key-limit-updated",
        course=updated,
        target_type="group",
        target_id=group_id,
        changes={"key_limit": {
            "before": next(g.get("key_limit", 1) for g in course["groups"] if g["id"] == group_id),
            "after": key_limit,
        }},
    )
    stage_course_audit(course, updated, [event])
    if not save_course_changes(courses, course, updated):
        return _course_write_conflict()
    flush_course_audit(deps, course["_id"])
    return jsonify(_serialize_value(updated))


def list_course_api_keys_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    can_request_api_key = deps["can_request_api_key"]
    can_manage_people = deps["can_manage_people"]
    _iter_course_api_keys = deps["_iter_course_api_keys"]
    _serialize_api_key_summary = deps["_serialize_api_key_summary"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404
    if not can_request_api_key(course, requester_id or email, is_admin):
        return jsonify({"error": "Course access is required."}), 403
    can_manage_course_people = can_manage_people(course, requester_id or email, is_admin)

    normalized_requester = normalize_str(requester_id or email).lower()
    requester_group_ids = {
        normalize_str(group.get("id")).lower()
        for group in course.get("groups", [])
        if isinstance(group, dict)
        and (
            normalized_requester in {normalize_str(member_id).lower() for member_id in group.get("memberIds", [])}
            or normalize_str(email).lower() in {normalize_str(member_id).lower() for member_id in group.get("memberIds", [])}
        )
    }

    result: list[dict[str, Any]] = []
    entries = []
    for entry in _iter_course_api_keys(course):
        owner_type = normalize_str(entry.get("owner_type")).lower() or "person"
        owner_id = normalize_str(entry.get("owner_id")).lower()
        if not is_admin and not can_manage_course_people:
            if owner_type == "person" and owner_id != normalized_requester:
                continue
            if owner_type == "group" and owner_id not in requester_group_ids:
                continue
        entries.append(entry)

    owners = {normalize_str(entry.get("owner_id")).lower() for entry in entries
              if normalize_str(entry.get("owner_type")).lower() in ("", "person")}
    by_id, by_email = load_accounts(deps["users"], owners)
    accounts = {**by_email, **by_id}
    for entry in entries:
        result.append(_serialize_api_key_summary(entry, course, accounts=accounts))

    result.sort(key=lambda item: normalize_str(item.get("key_name")))
    return jsonify(_serialize_value(result))


def regenerate_course_api_key_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_keys = deps["api_keys"]
    can_request_api_key = deps["can_request_api_key"]
    can_manage_people = deps["can_manage_people"]
    _get_owner_key_limit = deps["_get_owner_key_limit"]
    _parse_iso_datetime = deps["_parse_iso_datetime"]
    regenerate_course_api_key = deps["regenerate_course_api_key"]
    resolve_course_key_owner = deps["resolve_course_key_owner"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]
    _resolve_user_record = deps["_resolve_user_record"]
    _is_user_active = deps["_is_user_active"]
    API_KEY_REGENERATION_COOLDOWN = deps["API_KEY_REGENERATION_COOLDOWN"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity

    data = request.get_json(silent=True)
    if data is None and not request.get_data():
        data = {}
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    requester_id = _resolve_requester_user_id(email)
    if not can_request_api_key(course, requester_id or email, is_admin):
        return jsonify({"error": "Course access is required."}), 403

    target = _key_target(data)
    if not target:
        return _bad_request("Invalid or conflicting key owner.")
    owner_type, owner_id = target
    normalized_requester = normalize_str(requester_id or email).lower()
    can_manage_course_people = can_manage_people(course, requester_id or email, is_admin)

    if not is_admin and not can_manage_course_people:
        if owner_type == "group":
            return jsonify({"error": "Instructor, teaching assistant, or admin access is required for group keys."}), 403
        else:
            owner_type = "person"
            owner_id = normalized_requester
    elif owner_type == "group":
        target_group_id = owner_id
        target_group = next(
            (
                group
                for group in course.get("groups", [])
                if isinstance(group, dict) and normalize_str(group.get("id")).lower() == normalize_str(target_group_id).lower()
            ),
            None,
        )
        if target_group is None:
            return _bad_request("groupId is required for group keys.")
        owner_id = normalize_str(target_group.get("id"))
        owner_type = "group"
    else:
        owner_type = "person"
        owner_id = normalize_str(owner_id or normalized_requester)

    owner_id = normalize_str(owner_id or normalized_requester).lower()
    try:
        resolved_owner = resolve_course_key_owner(course, owner_type, owner_id)
    except ValueError as exc:
        if is_admin and owner_type == "person" and owner_id == normalized_requester:
            resolved_owner = {"owner_type": "person", "owner_id": normalized_requester}
        else:
            return _bad_request(str(exc))
    owner_type = resolved_owner["owner_type"]
    owner_id = resolved_owner["owner_id"]
    if owner_type == "group":
        group = next((g for g in course.get("groups", []) if g.get("id") == owner_id), None)
        if group is None or group.get("is_active", True) is not True:
            return jsonify({"error": "Resume the group before generating shared keys."}), 403

    owner_record = None
    if owner_type == "person":
        owner_record = _resolve_user_record(owner_id, owner_id)
        if owner_record is not None and not _is_user_active(owner_record):
            return jsonify({
                "error": {
                    "message": "API keys cannot be generated for an inactive account.",
                    "type": "permission_error",
                    "code": "account_inactive",
                }
            }), 403

    key_name = normalize_str(data.get("keyName") or data.get("key_name") or "key-1")[:64].strip() or "key-1"
    slot_index = _slot(data, 1)
    if slot_index is None:
        return _bad_request("slotIndex must be a positive integer.")

    owner_key_limit = _get_owner_key_limit(course, owner_type, owner_id, owner_record)
    if slot_index > owner_key_limit:
        return _bad_request(
            f"Key slot {slot_index} exceeds this owner's limit ({owner_key_limit})."
        )

    if owner_record and owner_record.get("_id"):
        # Never move a pending handout before its roster identity has been linked.
        if owner_record["id"] != owner_id:
            raise KeyConflict()
        reconcile_person_keys(api_keys, owner_record["email"], owner_id, course_id=course["id"])

    owner_keys = [
        entry
        for entry in api_keys.find({"course_id": course["id"], "owner_id": owner_id})
        if normalize_str(entry.get("owner_type")).lower() == owner_type
        and normalize_str(entry.get("owner_id")).lower() == owner_id
    ]
    matches = [entry for entry in owner_keys if key_slot(entry) == slot_index]
    if len(matches) > 1:
        raise KeyConflict()
    target_key = matches[0] if matches else None

    is_handout_action = owner_type == "group" or (
        owner_type == "person"
        and owner_id not in {normalized_requester, normalize_str(email).lower()}
    )
    target_key_created_at = _parse_iso_datetime(target_key.get("created")) if isinstance(target_key, dict) else None
    account_revision = (owner_record or {}).get("account_revision", 0)
    if target_key and (target_key.get("issue_pending")
                       or target_key.get("account_revision", 0) != account_revision
                       or target_key.get("owner_revision", 0) != owner_revision(course, owner_type, owner_id)):
        target_key_created_at = None
    if target_key_created_at and not target_key_created_at.tzinfo:
        target_key_created_at = target_key_created_at.replace(tzinfo=timezone.utc)
    if target_key_created_at is not None and datetime.now(timezone.utc) - target_key_created_at < API_KEY_REGENERATION_COOLDOWN:
        remaining = API_KEY_REGENERATION_COOLDOWN - (datetime.now(timezone.utc) - target_key_created_at)
        minutes = max(1, int(remaining.total_seconds() // 60) + (1 if remaining.total_seconds() % 60 else 0))
        return jsonify({"error": f"Please wait {minutes} minute(s) before generating another key."}), 429

    ownership = {
        "owner_type": owner_type,
        "owner_id": owner_id,
        "key_name": key_name,
        "slot_index": slot_index,
        "group_created_by": normalized_requester if is_handout_action else None,
    }

    event = build_audit_event(deps, "generate-key", course=course, target_type=owner_type,
                              target_id=owner_id, metadata=ownership)
    # Refuse a full audit backlog before replacing the old credential.
    audit_patch = {}
    stage_course_audit(target_key or {}, audit_patch, [event])
    key_doc = regenerate_course_api_key(
        course, api_keys, requester_id or email, ownership, expected=target_key,
        account_revision=account_revision, issue_pending=True,
    )
    stored = api_keys.find_one({"key_id": key_doc["key_id"]})
    if not stored or stored.get("hash") != hash_api_key(key_doc["api_key"]):
        raise KeyConflict()
    # A crash or a policy change before finalization leaves only a denied,
    # immediately replaceable hash. Never restore the previous credential.
    current_course = get_course_record(courses, course_id)
    if (not current_course or not key_is_active(dict(stored, issue_pending=False),
                                               users=deps["users"], course=current_course)
            or not can_request_api_key(current_course, requester_id or email, is_admin)
            or (is_handout_action and not can_manage_people(current_course, requester_id or email, is_admin))):
        raise KeyConflict()

    # A concurrent delivery may have drained the previous batch meanwhile.
    if stored.get(PENDING_COURSE_AUDIT) != (target_key or {}).get(PENDING_COURSE_AUDIT):
        raise KeyConflict()
    save_key(api_keys, stored, dict(audit_patch, issue_pending=False))
    flush_audit(deps, api_keys, stored["_id"])
    return jsonify(_serialize_value(key_doc))


def delete_course_api_key_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_keys = deps["api_keys"]
    can_manage_people = deps["can_manage_people"]
    _bad_request = deps["_bad_request"]
    _serialize_api_key_summary = deps["_serialize_api_key_summary"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    target = _key_target(data, explicit=True)
    slot = _slot(data)
    if not target or not slot:
        return _bad_request("Provide one owner type, owner ID and positive slotIndex.")
    owner_type, owner_id = target
    requester = _resolve_requester_user_id(email) or email
    if not can_manage_people(course, requester, is_admin):
        if owner_type != "person" or owner_id not in {requester.lower(), email.lower()}:
            return jsonify({"error": "You may only delete your own keys."}), 403
    if not is_integer(course.get("id")):
        return _bad_request("Numeric course ID required.")
    query = {"course_id": course["id"]}
    existing = api_keys.find_one(dict(query, owner_type=owner_type, owner_id=owner_id, slot_index=slot))
    if not existing or existing.get("deleted_at"):
        return jsonify({"error": "API key not found"}), 404
    event = build_audit_event(deps, "delete-key", course=course, target_type=owner_type,
        target_id=owner_id, metadata={"owner_type": owner_type, "owner_id": owner_id,
                                    "key_name": existing.get("key_name"), "slot_index": slot})
    changes = {"hash": "", "is_active": False, "deleted_at": datetime.now(timezone.utc).isoformat()}
    audited_update(deps, api_keys, existing, changes, event)
    return jsonify({"message": "API key hash removed", "deleted": 1,
                    "key": _serialize_api_key_summary({**existing, **changes})})


def delete_all_course_keys(deps, course_id):
    if not deps["require_admin"]()[0]:
        return jsonify({"error": "Admin access is required."}), 403
    if request.get_json(silent=True) != {"confirm": "DELETE ALL KEYS"}:
        return deps["_bad_request"]("Explicit bulk deletion confirmation required.")
    course = deps["get_course_record"](deps["courses"], course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404
    if not _course_is_active(course):
        return _reject_if_course_closed(course)
    count = 0
    for key in deps["_iter_course_api_keys"](course):
        if key.get("deleted_at"):
            continue
        event = build_audit_event(deps, "course-api-keys-deleted", course=course,
            target_type="course", target_id=course["id"], changes={"key_id": key.get("key_id")})
        audited_update(deps, deps["api_keys"], key, {
            "hash": "", "is_active": False, "deleted_at": datetime.now(timezone.utc).isoformat(),
        }, event)
        count += 1
    return jsonify({"message": "API keys deleted", "deleted": count})


def update_course_api_key_status_route(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_keys = deps["api_keys"]
    can_manage_people = deps["can_manage_people"]
    set_course_api_key_active_state = deps["set_course_api_key_active_state"]
    _bad_request = deps["_bad_request"]
    _serialize_value = deps["_serialize_value"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    closed_response = _reject_if_course_closed(course)
    if closed_response is not None:
        return closed_response

    if not is_admin and not can_manage_people(course, requester_id or email, is_admin):
        return jsonify({"error": "Instructor or admin access is required."}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    target = _key_target(data)
    if not target or not target[1]:
        return _bad_request("Invalid or conflicting key owner.")
    owner_type, owner_id = target
    key_name = normalize_str(data.get("keyName") or data.get("key_name") or "key-1")[:64].strip() or "key-1"
    slot_index = _slot(data)
    if not slot_index:
        return _bad_request("slotIndex must be a positive integer.")

    raw_is_active = data.get("isActive") if "isActive" in data else data.get("is_active")
    if not isinstance(raw_is_active, bool) or data.get("is_active", raw_is_active) is not raw_is_active:
        return _bad_request("isActive must be a boolean.")
    account = None
    if raw_is_active:
        if owner_type == "person":
            account = deps["_resolve_user_record"](owner_id, owner_id)
            if account and not deps["_is_user_active"](account):
                return jsonify({"error": "Cannot enable a key for an inactive account."}), 403
        if owner_type == "group":
            group = next((g for g in course.get("groups", []) if g.get("id") == owner_id), None)
            if group is None or group.get("is_active", True) is not True:
                return jsonify({"error": "Resume the group before enabling shared keys."}), 403
        owner_limit = deps["_get_owner_key_limit"](course, owner_type, owner_id, account)
        if slot_index > owner_limit:
            return _bad_request(
                f"Key slot {slot_index} exceeds this owner's limit ({owner_limit})."
            )

    try:
        updated_key = set_course_api_key_active_state(
            course,
            api_keys,
            owner_type,
            owner_id,
            key_name,
            slot_index,
            bool(raw_is_active),
            account_revision=(account or {}).get("account_revision", 0),
            event=build_audit_event(deps, "course-api-key-status-updated", course=course,
                target_type=owner_type, target_id=owner_id,
                changes={"slot_index": slot_index, "is_active": raw_is_active}),
        )
    except ValueError as exc:
        if str(exc) == "API key not found.":
            return jsonify({"error": "API key not found."}), 404
        return _bad_request("Unable to update API key status.")

    flush_audit(deps, api_keys, updated_key["_id"])
    return jsonify({"message": "API key status updated successfully."})


def get_course_api_history(deps: dict[str, Any], course_id: str):
    require_requester_identity = deps["require_requester_identity"]
    _resolve_requester_user_id = deps["_resolve_requester_user_id"]
    get_course_record = deps["get_course_record"]
    courses = deps["courses"]
    api_history = deps["api_history"]
    filter_visible_courses = deps["filter_visible_courses"]
    _serialize_value = deps["_serialize_value"]
    can_manage_people = deps["can_manage_people"]
    normalize_str = deps["normalize_str"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401
    email, is_admin = identity
    requester_id = _resolve_requester_user_id(email)

    course = get_course_record(courses, course_id)
    if not course:
        return jsonify({"error": "Course not found"}), 404

    visible = filter_visible_courses([_serialize_value(course)], requester_id or email, is_admin)
    if not visible:
        return jsonify({"error": "Not found"}), 404

    flush_course_audit(deps, course["_id"])
    for row in deps["_iter_course_api_keys"](course):
        if row.get(PENDING_COURSE_AUDIT):
            flush_audit(deps, deps["api_keys"], row["_id"])
    course_numeric_id = course.get("id") if isinstance(course.get("id"), int) else None
    if course_numeric_id is not None:
        query = {"course_id": course_numeric_id}
    else:
        course_code = normalize_str(course.get("code"))
        if not course_code:
            return jsonify([])
        query = {"c_id": course_code}
    if not can_manage_people(course, requester_id or email, is_admin):
        query["u_id"] = _resolve_requester_user_id(email)

    rows = [_serialize_value(item) for item in api_history.find(query)]
    return jsonify(rows)
