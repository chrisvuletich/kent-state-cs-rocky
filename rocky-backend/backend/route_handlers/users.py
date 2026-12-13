from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from bson import ObjectId
from flask import jsonify, request
from mongita.errors import DuplicateKeyError as LocalDuplicate
from pymongo.errors import DuplicateKeyError, PyMongoError
from backend.course_actions import RosterBusy, key_guard
from backend.route_handlers.audit import (
    AuditConflict, audited_update, build_audit_event, flush_audit, stage_course_audit,
)


def insert_account(deps, collection, row, action, target_type):
    if collection.find_one({"email": row["email"]}):
        raise AuditConflict()
    oid = ObjectId()
    row.update(_id=oid, id=str(oid))
    event = build_audit_event(deps, action, target_type=target_type, target_id=row["id"],
                              changes={k: row[k] for k in ("email", "role", "is_active")})
    stage_course_audit({}, row, [event])
    try:
        collection.insert_one(row)
    except DuplicateKeyError as error:
        raise AuditConflict() from error
    flush_audit(deps, collection, oid)
    return row


@contextmanager
def edit_lock(deps, name):
    """Short, cross-worker lock. A competing write returns a retryable conflict."""
    locks = deps["users"].database["maintenance_locks"]
    token = ObjectId()
    try:
        locks.insert_one({"_id": name, "token": token,
                          "expires_at": datetime.now(timezone.utc) + timedelta(minutes=10)})
    except (DuplicateKeyError, LocalDuplicate) as error:
        raise AuditConflict() from error
    try:
        yield
    finally:
        locks.delete_many({"_id": name, "token": token})


@contextmanager
def account_edit(deps):
    """Serialize admin status changes so two admins cannot disable each other."""
    with edit_lock(deps, "account_edit"):
        actor = deps["users"].find_one({"email": deps["require_requester_identity"]()[0]})
        if not actor or not actor.get("is_active", True) or deps["_user_role"](actor) != "admin":
            raise AuditConflict()
        yield actor["email"]


def apply_account_change(deps, email, changes, action, target_type, target_id):
    with account_edit(deps) as actor, edit_lock(deps, "identity:" + email):
        # A different registered, active admin must remain after every demotion.
        if email == actor and (changes.get("is_active") is False or changes.get("is_admin") is False):
            raise AuditConflict()
        write_locked_account_change(deps, email, changes, action, target_type, target_id)


def write_locked_account_change(deps, email, changes, action, target_type, target_id):
    """Caller holds the admin and identity locks. Registered accounts are authoritative."""
    user = deps["users"].find_one({"email": email})
    entry = deps["whitelist_users"].find_one({"email": email})
    if entry and entry.get("removed_at"):
        entry = None
    if target_type == "whitelist-user" and (not entry or entry.get("id") != target_id):
        raise AuditConflict()
    before = user or entry
    if not before:
        raise AuditConflict()
    event = build_audit_event(deps, action, target_type=target_type, target_id=target_id,
        changes={k: {"before": before.get(k), "after": v} for k, v in changes.items()})
    removing = action == "whitelist-removed"
    if removing:
        changes = dict(changes, removed_at=datetime.now(timezone.utc).isoformat())
    if user:
        patch = dict(changes)
        if removing:
            removed_at = patch.pop("removed_at")
            patch["whitelist_removed_at"] = removed_at if user.get("is_active", True) else None
        elif "is_active" in changes:
            patch["whitelist_removed_at"] = None
        if changes.get("is_active") is False:
            # This write, not the later sweep of key flags, invalidates personal keys.
            patch["account_revision"] = uuid4().hex
        audited_update(deps, deps["users"], user, patch, event)
        if entry:
            deps["whitelist_users"].update_one({"_id": entry["_id"]}, {"$set": changes})
            if removing:
                flush_audit(deps, deps["whitelist_users"], entry["_id"])
    else:
        audited_update(deps, deps["whitelist_users"], entry, changes, event)
    if "is_active" in changes:
        try:
            set_user_api_keys_active_state(deps["api_keys"], before, changes["is_active"])
        except Exception as error:
            if not user:
                raise
            deps["logger"].warning("account.key_sync_pending error_type=%s", type(error).__name__)


def set_user_api_keys_active_state(api_keys, user_record: dict[str, Any], is_active: bool) -> int:
    identifiers = {
        str(user_record.get(field) or "").strip().lower()
        for field in ("id", "_id", "email")
    }
    identifiers.discard("")
    if not identifiers:
        return 0

    updated_count = 0
    for key in api_keys.find({"owner_id": {"$in": sorted(identifiers)}}):
        if not isinstance(key, dict):
            continue
        if str(key.get("owner_type") or "person").strip().lower() != "person":
            continue
        if str(key.get("owner_id") or "").strip().lower() not in identifiers:
            continue

        updated = dict(key)
        if not is_active:
            # Preserve keys that were already disabled for another reason so
            # account reactivation cannot accidentally turn them back on.
            if updated.get("is_active") is False and updated.get("disabled_reason") not in {"course", "limit"}:
                continue
            updated["is_active"] = False
            updated["disabled_reason"] = "account-inactive"
        else:
            # Course keys stay suspended after account reactivation and must be
            # explicitly regenerated or re-enabled. Only the default user key
            # is safe to restore automatically.
            if updated.get("key_scope") != "user-default" or updated.get("disabled_reason") != "account-inactive":
                continue
            updated["is_active"] = True
            updated.pop("disabled_reason", None)
        updated_count += api_keys.update_one(key_guard(key), {"$set": {
            "is_active": updated["is_active"], "disabled_reason": updated.get("disabled_reason"),
        }}).modified_count
    return updated_count


def create_user(deps: dict[str, Any]):
    require_admin = deps["require_admin"]
    validate_user_payload = deps["validate_user_payload"]
    users = deps["users"]
    _bad_request = deps["_bad_request"]
    _default_user_settings = deps["_default_user_settings"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    cleaned, error = validate_user_payload(request.get_json(silent=True))
    if error:
        return _bad_request(error)

    cleaned["created_at"] = datetime.now(timezone.utc).isoformat()
    cleaned["settings"] = _default_user_settings()
    with account_edit(deps), edit_lock(deps, "identity:" + cleaned["email"]):
        insert_account(deps, users, cleaned, "user-created", "user")
    try:
        deps["reconcile_course_members_for_user"](deps["courses"], cleaned)
    except (PyMongoError, RosterBusy) as error:
        # The account is committed. Sign-in retries pending links, not the insert.
        deps["logger"].warning("account.roster_sync_pending error_type=%s", type(error).__name__)
    return jsonify({"message": "User created"})


def get_users(deps: dict[str, Any]):
    require_admin = deps["require_admin"]
    users = deps["users"]
    _serialize_user = deps["_serialize_user"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    result = [_serialize_user(user) for user in users.find()]
    return jsonify(result)


def bulk_update_users(deps: dict[str, Any]):
    """Apply an activation state to a deliberately selected set of accounts."""
    require_admin = deps["require_admin"]
    require_requester_identity = deps["require_requester_identity"]
    _resolve_user_record = deps["_resolve_user_record"]
    _bad_request = deps["_bad_request"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403
    requester_email, requester_detail = require_requester_identity()
    if requester_email is None:
        return jsonify(requester_detail[0]), requester_detail[1]

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")
    user_ids = data.get("user_ids")
    is_active = data.get("is_active")
    if not isinstance(user_ids, list) or not user_ids or not all(isinstance(value, str) and value.strip() for value in user_ids):
        return _bad_request("user_ids must be a non-empty list of user IDs.")
    if not isinstance(is_active, bool):
        return _bad_request("is_active must be a boolean.")

    resolved_users = []
    missing: list[str] = []
    for user_id in dict.fromkeys(value.strip() for value in user_ids):
        user = _resolve_user_record(user_id, None)
        if user:
            resolved_users.append(user)
        else:
            missing.append(user_id)
    if not is_active and any(
        str(user.get("email") or "").strip().lower() == requester_email for user in resolved_users
    ):
        return jsonify({"error": "Administrators cannot deactivate their own account."}), 409
    updated: list[str] = []
    for user in resolved_users:
        resolved_id = user["id"]
        resolved_email = str(user.get("email") or "").strip().lower()
        apply_account_change(deps, resolved_email, {"is_active": is_active},
                             "user-bulk-status-updated", "user", resolved_id)
        updated.append(resolved_id)

    return jsonify({"updated_ids": updated, "missing_ids": missing, "is_active": is_active})


def get_user(deps: dict[str, Any], user_id: str):
    require_admin = deps["require_admin"]
    _resolve_user_record = deps["_resolve_user_record"]
    _serialize_user = deps["_serialize_user"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    user = _resolve_user_record(user_id, None)
    if not user:
        return jsonify({"error": "User not found"}), 404
    return jsonify(_serialize_user(user))


def update_user(deps: dict[str, Any], user_id: str):
    require_admin = deps["require_admin"]
    require_requester_identity = deps["require_requester_identity"]
    _resolve_user_record = deps["_resolve_user_record"]
    _bad_request = deps["_bad_request"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403
    requester_email, requester_detail = require_requester_identity()
    if requester_email is None:
        return jsonify(requester_detail[0]), requester_detail[1]

    user = _resolve_user_record(user_id, None)
    if not user:
        return jsonify({"error": "User not found"}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return _bad_request("Request body must be a non-empty JSON object.")

    allowed_fields = {"is_active", "is_admin", "role"}
    if not set(data).issubset(allowed_fields):
        return _bad_request("Only is_active, is_admin, and role may be updated through this endpoint.")
    if any(not isinstance(data.get(key), bool) for key in {"is_active", "is_admin"} & set(data)):
        return _bad_request("is_active and is_admin must be booleans.")
    if "role" in data and data["role"] not in ("student", "instructor", "admin"):
        return _bad_request("role must be one of: student, instructor, admin.")

    if "role" in data and "is_admin" in data and (data["role"] == "admin") != data["is_admin"]:
        return _bad_request("Conflicting role and is_admin.")
    is_requester = str(user.get("email") or "").strip().lower() == requester_email
    removes_admin_access = (
        data.get("is_active") is False
        or data.get("is_admin") is False
        or ("role" in data and data["role"] != "admin")
    )
    if is_requester and removes_admin_access:
        return jsonify({"error": "Administrators cannot deactivate or demote their own account."}), 409

    changes = {key: bool(value) for key, value in data.items()}
    if "role" in data:
        changes["role"] = data["role"]
        changes["is_admin"] = data["role"] == "admin"
    elif "is_admin" in data:
        changes["role"] = "admin" if data["is_admin"] else "student"
    apply_account_change(deps, user["email"], changes, "user-updated", "user", user["id"])
    return jsonify({"message": "User updated"})


def delete_user(deps: dict[str, Any], user_id: str):
    require_admin = deps["require_admin"]
    _resolve_user_record = deps["_resolve_user_record"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    user = _resolve_user_record(user_id, None)
    if not user:
        return jsonify({"error": "User not found"}), 404

    return jsonify({"error": "User deletion is disabled. Use account activation controls."}), 405
