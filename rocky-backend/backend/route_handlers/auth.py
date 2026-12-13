from __future__ import annotations

from contextlib import nullcontext
from hashlib import sha256
from datetime import datetime, timezone
from typing import Any

from bson import ObjectId
from backend.route_handlers.users import account_edit, edit_lock, insert_account, apply_account_change, write_locked_account_change
from backend.route_handlers.audit import AuditConflict, flush_audit
from flask import jsonify, request
from mongita.collection import Collection as MongitaCollection
from pymongo.errors import DuplicateKeyError

from backend.course_actions import save_key
from backend.api_key_generator import generate_api_key_id, generate_hidden_api_key_pair


DEFAULT_USER_API_KEY_NAME = "default"


def _document_id_str(document: dict[str, Any]) -> str:
    raw_id = document.get("_id")
    if raw_id is not None:
        return str(raw_id).strip().lower()
    fallback_id = document.get("id")
    return fallback_id.strip().lower() if isinstance(fallback_id, str) else ""


def _find_default_user_api_key(api_keys, owner_id: str):
    return api_keys.find_one({
        "key_scope": "user-default", "owner_type": "person",
        "owner_id": owner_id, "key_name": DEFAULT_USER_API_KEY_NAME,
        "course_id": None, "c_id": None,
    })


def ensure_default_api_key_for_user(deps: dict[str, Any], user_record: dict[str, Any] | None):
    if not isinstance(user_record, dict):
        return None

    owner_id = _document_id_str(user_record)
    if not owner_id:
        return None

    api_keys = deps["api_keys"]
    existing = _find_default_user_api_key(api_keys, owner_id)
    _, expected_hash = generate_hidden_api_key_pair(owner_id)
    now = datetime.now(timezone.utc).isoformat()
    is_user_active = deps.get(
        "_is_user_active",
        lambda record: bool(record.get("is_active", True)),
    )
    user_is_active = is_user_active(user_record)

    if existing and (existing.get("deleted_at") or existing.get("revoked_at") or (
        existing.get("is_active") is False and existing.get("disabled_reason") != "account-inactive"
    )):
        return existing
    if isinstance(existing, dict) and existing.get("hash") and not existing.get("deleted_at"):
        existing_key_id = existing.get("key_id") if isinstance(existing.get("key_id"), str) else ""
        expected_active = existing.get("is_active", True) is not False if user_is_active else False
        requires_update = (
            not existing_key_id.strip()
            or existing.get("hash") != expected_hash
            or existing.get("is_active", True) is not expected_active
            or (not user_is_active and existing.get("disabled_reason") != "account-inactive")
            or (user_is_active and existing.get("disabled_reason") == "account-inactive")
        )
        if requires_update:
            updated_existing = dict(existing)
            updated_existing["key_id"] = existing_key_id.strip() or generate_api_key_id()
            updated_existing["hash"] = expected_hash
            updated_existing["is_active"] = user_is_active
            if user_is_active:
                updated_existing["disabled_reason"] = None
            else:
                updated_existing["disabled_reason"] = "account-inactive"
            updated_existing["updated_at"] = now
            save_key(api_keys, existing, {k: v for k, v in updated_existing.items() if k != "_id"})
            return updated_existing
        return existing

    existing_key_id = existing.get("key_id") if isinstance(existing, dict) and isinstance(existing.get("key_id"), str) else ""

    key_doc = {
        "key_id": existing_key_id.strip() or generate_api_key_id(),
        "owner_type": "person",
        "owner_id": owner_id,
        "key_scope": "user-default",
        "key_name": DEFAULT_USER_API_KEY_NAME,
        "slot_index": 0,
        "hash": expected_hash,
        "is_active": user_is_active,
        "expire": None,
        "created": existing.get("created") if isinstance(existing, dict) and existing.get("created") else now,
        "updated_at": now,
    }
    if not user_is_active:
        key_doc["disabled_reason"] = "account-inactive"

    if isinstance(existing, dict):
        key_doc["_id"] = existing.get("_id")
        save_key(api_keys, existing, {k: v for k, v in key_doc.items() if k != "_id"})
        return key_doc

    try:
        api_keys.insert_one(key_doc)
    except DuplicateKeyError:
        winner = _find_default_user_api_key(api_keys, owner_id)
        if winner is None:
            raise
        return winner
    return key_doc


def get_preview_users(deps: dict[str, Any]):
    settings = deps["settings"]
    users = deps["users"]
    whitelist_users = deps["whitelist_users"]
    _serialize_user = deps["_serialize_user"]
    normalize_str = deps["normalize_str"]
    _is_user_active = deps["_is_user_active"]
    _default_user_settings = deps["_default_user_settings"]

    if not settings.enable_preview_login:
        return jsonify({"error": "Not found"}), 404
    ok, _ = deps["require_internal_proxy"]()
    if not ok:
        return jsonify({"error": "Trusted proxy access is required."}), 403

    result = [_serialize_user(user) for user in users.find()]
    known_emails = {normalize_str(user.get("email")).lower() for user in result if isinstance(user, dict)}
    for entry in whitelist_users.find():
        email = normalize_str(entry.get("email")).lower()
        if not email or email in known_emails or entry.get("removed_at"):
            continue
        result.append(
            _serialize_user(
                {
                    "id": normalize_str(entry.get("id")),
                    "first_name": normalize_str(entry.get("first_name")),
                    "last_name": normalize_str(entry.get("last_name")),
                    "email": email,
                    "role": deps["_user_role"](entry),
                    "is_admin": bool(entry.get("is_admin")),
                    "is_active": _is_user_active(entry),
                    "settings": entry.get("settings", _default_user_settings()),
                    "created_at": entry.get("created_at"),
                }
            )
        )
    return jsonify(result)


def get_session_user(deps: dict[str, Any]):
    ok, _ = deps["require_internal_proxy"]()
    if not ok:
        return jsonify({"error": "Trusted proxy access is required."}), 403
    normalize_str = deps["normalize_str"]
    is_valid_email = deps["is_valid_email"]
    _bad_request = deps["_bad_request"]
    _serialize_user = deps["_serialize_user"]
    email = normalize_str(request.args.get("email")).lower()
    if not is_valid_email(email):
        return _bad_request("A valid email query parameter is required.")

    users = deps["users"]
    # Session refresh is not a login. Never cache account roles or activation.
    options = {} if isinstance(users, MongitaCollection) else {
        "projection": {field: 1 for field in (
            "id", "email", "first_name", "last_name", "is_active", "role",
            "is_admin", "settings", "created_at", "preview_key_version",
        )}
    }
    user_record = users.find_one({"email": email}, **options)
    if not user_record:
        return jsonify({"error": "User not found"}), 404

    # Local preview accounts have no Microsoft callback to provision their key.
    if deps["settings"].enable_preview_login:
        _, digest = generate_hidden_api_key_pair(_document_id_str(user_record))
        version = sha256(("preview:" + digest).encode()).hexdigest()
        if user_record.get("preview_key_version") != version:
            ensure_default_api_key_for_user(deps, user_record)
            users.update_one({"_id": user_record["_id"]}, {"$set": {"preview_key_version": version}})
    return jsonify(_serialize_user(user_record))


def microsoft_login(deps: dict[str, Any]):
    ok, _ = deps["require_internal_proxy"]()
    if not ok:
        return jsonify({"error": "Trusted proxy access is required."}), 403
    settings = deps["settings"]
    _normalize_oauth_payload = deps["_normalize_oauth_payload"]
    _bad_request = deps["_bad_request"]
    _is_kent_email = deps["_is_kent_email"]
    users = deps["users"]
    _default_user_settings = deps["_default_user_settings"]
    _serialize_user = deps["_serialize_user"]
    whitelist_users = deps["whitelist_users"]
    normalize_str = deps["normalize_str"]
    _is_user_active = deps["_is_user_active"]
    _user_role = deps["_user_role"]
    logger = deps["logger"]
    reconcile_course_members_for_user = deps["reconcile_course_members_for_user"]
    courses = deps["courses"]

    if not settings.enable_microsoft_oauth:
        return jsonify({"error": "Not found"}), 404

    cleaned, payload_error = _normalize_oauth_payload(request.get_json(silent=True))
    if payload_error:
        logger.warning("[oauth] login denied: invalid payload (%s)", payload_error)
        return _bad_request(payload_error)

    email = cleaned["email"]
    first_name = cleaned["first_name"]
    last_name = cleaned["last_name"]
    # Only external identities have a separately editable approval. Kent first
    # logins remain independent and use the unique email index for concurrency.
    external = not _is_kent_email(email)
    with edit_lock(deps, "identity:" + email) if external else nullcontext():
        approved = None
        if external:
            approved = whitelist_users.find_one({"email": email})
            if not approved or approved.get("removed_at"):
                return jsonify({"error": "This email is not approved for access."}), 403

        user_record = users.find_one({"email": email})
        if not user_record:
            role = _user_role(approved) if approved else "student"
            oid = ObjectId()
            row = {
                "_id": oid, "id": str(oid), "email": email,
                "first_name": first_name, "last_name": last_name,
                "role": role, "is_admin": role == "admin",
                "is_active": _is_user_active(approved) if approved else True,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "settings": (approved or {}).get("settings") or _default_user_settings(),
            }
            try:
                users.insert_one(row)
            except DuplicateKeyError:
                # The normalized email index serializes concurrent first logins.
                user_record = users.find_one({"email": email})
                if user_record is None:
                    raise
            else:
                user_record = row
        if user_record.get("first_name") != first_name or user_record.get("last_name") != last_name:
            users.update_one({"_id": user_record["_id"]}, {"$set": {"first_name": first_name, "last_name": last_name}})
            user_record = users.find_one({"email": email})
        if approved and not _is_user_active(approved) and _is_user_active(user_record):
            raise AuditConflict()
    reconcile_course_members_for_user(courses, user_record)
    ensure_default_api_key_for_user(deps, user_record)
    return jsonify({"ok": True, "user": _serialize_user(user_record)})


def get_oauth_whitelist(deps: dict[str, Any]):
    require_admin = deps["require_admin"]
    whitelist_users = deps["whitelist_users"]
    _serialize_whitelist_user = deps["_serialize_whitelist_user"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    result = [_serialize_whitelist_user(entry) for entry in whitelist_users.find() if not entry.get("removed_at")]
    return jsonify(result)


def add_oauth_whitelist_entry(deps: dict[str, Any]):
    require_admin = deps["require_admin"]
    _bad_request = deps["_bad_request"]
    normalize_str = deps["normalize_str"]
    is_valid_email = deps["is_valid_email"]
    _is_kent_email = deps["_is_kent_email"]
    whitelist_users = deps["whitelist_users"]
    require_requester_identity = deps["require_requester_identity"]
    _default_user_settings = deps["_default_user_settings"]
    _serialize_whitelist_user = deps["_serialize_whitelist_user"]
    logger = deps["logger"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _bad_request("Request body must be a JSON object.")

    first_name = normalize_str(payload.get("firstName") or payload.get("first_name"))
    last_name = normalize_str(payload.get("lastName") or payload.get("last_name"))
    email = normalize_str(payload.get("email")).lower()
    role = normalize_str(payload.get("role")).lower() or "student"

    if not first_name:
        return _bad_request("firstName is required.")
    if not last_name:
        return _bad_request("lastName is required.")
    if not is_valid_email(email):
        return _bad_request("A valid email is required.")
    if _is_kent_email(email):
        return _bad_request("@kent.edu emails should not be added to the external whitelist.")
    if role not in {"student", "instructor", "admin"}:
        return _bad_request("role must be one of: student, instructor, admin.")

    identity = require_requester_identity()
    requester_email = ""
    if identity[0] is not None:
        requester_email, _ = identity

    created = {
        "first_name": first_name,
        "last_name": last_name,
        "email": email,
        "role": role,
        "is_admin": role == "admin",
        "is_active": True,
        "settings": _default_user_settings(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": requester_email,
    }
    with account_edit(deps) as actor, edit_lock(deps, "identity:" + email):
        existing = whitelist_users.find_one({"email": email})
        if existing and existing.get("removed_at"):
            if not flush_audit(deps, whitelist_users, existing["_id"]):
                raise AuditConflict()
            existing = whitelist_users.find_one({"email": email})
        if existing:
            return jsonify({"message": "Whitelist entry already exists.", "entry": _serialize_whitelist_user(existing)})
        linked = deps["users"].find_one({"email": email})
        if linked:
            if actor == email:
                raise AuditConflict()
            # Readmission reverses removal only, never an independent suspension.
            created["is_active"] = bool(linked.get("whitelist_removed_at") or deps["_is_user_active"](linked))
            changes = {k: created[k] for k in ("role", "is_admin", "is_active")}
            write_locked_account_change(deps, email, changes, "user-updated", "user", linked["id"])
        saved = insert_account(deps, whitelist_users, created, "whitelist-added", "whitelist-user")

    logger.info("[oauth] whitelist add success: %s", email)
    return jsonify({"message": "Whitelist entry added.", "entry": _serialize_whitelist_user(saved)}), 201


def update_or_delete_oauth_whitelist_entry(deps: dict[str, Any], entry_id: str):
    require_admin = deps["require_admin"]
    normalize_str = deps["normalize_str"]
    _bad_request = deps["_bad_request"]
    whitelist_users = deps["whitelist_users"]
    _serialize_whitelist_user = deps["_serialize_whitelist_user"]

    ok, err = require_admin()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403

    normalized_entry_id = normalize_str(entry_id)
    if not normalized_entry_id:
        return _bad_request("Invalid whitelist entry id.")

    entry = whitelist_users.find_one({"id": normalized_entry_id})
    if not entry:
        entry = whitelist_users.find_one({"_id": normalized_entry_id})
    if not entry or entry.get("removed_at"):
        return jsonify({"error": "Whitelist entry not found"}), 404

    entry_email = normalize_str(entry.get("email")).lower()

    if request.method == "PATCH":
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not payload:
            return _bad_request("Request body must be a JSON object.")
        allowed_fields = {"is_active", "role"}
        if not set(payload).issubset(allowed_fields):
            return _bad_request("Only is_active and role may be updated through this endpoint.")
        if "is_active" in payload and not isinstance(payload.get("is_active"), bool):
            return _bad_request("is_active must be a boolean.")
        role = normalize_str(payload.get("role")).lower() if "role" in payload else ""
        if "role" in payload and role not in {"student", "instructor", "admin"}:
            return _bad_request("role must be one of: student, instructor, admin.")

        changes: dict[str, Any] = {}
        if "is_active" in payload:
            changes["is_active"] = payload["is_active"]
        if "role" in payload:
            changes["role"] = role
            changes["is_admin"] = role == "admin"
        if changes.get("is_active") is False or changes.get("is_admin") is False:
            if entry_email == deps["require_requester_identity"]()[0]:
                raise AuditConflict()
        apply_account_change(deps, entry_email, changes, "whitelist-updated", "whitelist-user", entry_id)
        updated = whitelist_users.find_one({"_id": entry["_id"]})
        return jsonify({"message": "Whitelist entry updated.", "entry": _serialize_whitelist_user(updated)})

    if entry_email == deps["require_requester_identity"]()[0]:
        raise AuditConflict()
    apply_account_change(deps, entry_email, {"is_active": False},
                         "whitelist-removed", "whitelist-user", entry_id)
    return jsonify({"message": "Whitelist entry removed."})
