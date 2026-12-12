from __future__ import annotations

from typing import Any

from flask import jsonify, request


def _target(deps, values, requester):
    resolve = deps["_resolve_user_record"]
    uid, address = values.get("userId"), values.get("email")
    for name in ("userId", "email"):
        if name in values and (not isinstance(values[name], str) or not values[name].strip()):
            return None, True
    if uid:
        user = resolve(uid, None)
        if address and (not user or user.get("email") != address.strip().lower()):
            return None, True
        return user, False
    return resolve(None, address or requester), False


def get_user_settings(deps: dict[str, Any]):
    require_requester_identity = deps["require_requester_identity"]
    _can_access_user_record = deps["_can_access_user_record"]
    _get_settings_for_user = deps["_get_settings_for_user"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401

    email, is_admin = identity
    user_record, invalid = _target(deps, request.args, email)
    if invalid:
        return jsonify({"error": "Invalid or conflicting account identifiers."}), 400
    if not user_record:
        return jsonify({"error": "User not found"}), 404
    if not _can_access_user_record(email, is_admin, user_record):
        return jsonify({"error": "You may only access your own settings."}), 403

    settings_payload = _get_settings_for_user(user_record)
    return jsonify({"settings": settings_payload})


def patch_user_setting(deps: dict[str, Any], setting_key: str):
    require_requester_identity = deps["require_requester_identity"]
    _can_access_user_record = deps["_can_access_user_record"]
    _upsert_settings_for_user = deps["_upsert_settings_for_user"]
    _bad_request = deps["_bad_request"]
    normalize_str = deps["normalize_str"]
    ALLOWED_THEME_PREFERENCES = deps["ALLOWED_THEME_PREFERENCES"]
    ALLOWED_PROFILE_PICTURES = deps["ALLOWED_PROFILE_PICTURES"]

    identity = require_requester_identity()
    if identity[0] is None:
        return jsonify({"error": "Authentication headers are required."}), 401

    email, is_admin = identity
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request("Request body must be a JSON object.")

    user_record, invalid = _target(deps, data, email)
    if invalid:
        return jsonify({"error": "Invalid or conflicting account identifiers."}), 400
    if not user_record:
        return jsonify({"error": "User not found"}), 404
    if not _can_access_user_record(email, is_admin, user_record):
        return jsonify({"error": "You may only access your own settings."}), 403

    if setting_key == "themePreference":
        value = normalize_str(data.get("value")).lower()
        if value not in ALLOWED_THEME_PREFERENCES:
            allowed = ", ".join(sorted(ALLOWED_THEME_PREFERENCES))
            return _bad_request(f"themePreference must be one of: {allowed}.")
    elif setting_key == "profilePicture":
        value = normalize_str(data.get("value"))
        if value not in ALLOWED_PROFILE_PICTURES:
            allowed = ", ".join(sorted(ALLOWED_PROFILE_PICTURES))
            return _bad_request(f"profilePicture must be one of: {allowed}.")
    else:
        return _bad_request(f"Unsupported user setting key: {setting_key}.")

    current = _upsert_settings_for_user(user_record, setting_key, value)
    return jsonify({"settings": current})
