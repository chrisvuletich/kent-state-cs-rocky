from __future__ import annotations

import csv
import io
import json
import re
from itertools import islice
from datetime import datetime, timezone
from typing import Any

from bson import ObjectId
from mongita.collection import Collection as MongitaCollection
from mongita.errors import DuplicateKeyError as MongitaDuplicateKeyError
from pymongo.errors import DuplicateKeyError
from flask import Response, jsonify, request

PENDING_COURSE_AUDIT = "_pending_audit_events"
MAX_PENDING_COURSE_EVENTS = 100


class AuditBacklogFull(RuntimeError):
    """Refuse changes rather than growing an undeliverable audit backlog."""


ALLOWED_AUDIT_EVENTS = {
    "course-api-key-status-updated",
    "course-api-keys-deleted",
    "course-created",
    "course-deleted",
    "course-group-created",
    "course-group-updated",
    "course-group-deleted",
    "course-group-key-limit-updated",
    "course-group-member-added",
    "course-group-members-added",
    "course-group-join-settings-updated",
    "course-group-self-joined",
    "course-group-member-removed",
    "course-instructor-handout-limit-updated",
    "course-instructor-key-limit-updated",
    "course-member-key-limit-updated",
    "course-member-removed",
    "course-members-added",
    "course-metadata-updated",
    "course-status-updated",
    "delete-key",
    "generate-key",
    "analytics-export",
    "audit-export",
    "telemetry-purge",
    "telemetry-review",
    "user-bulk-status-updated",
    "user-created",
    "user-updated",
    "whitelist-added",
    "whitelist-removed",
    "whitelist-updated",
}
SENSITIVE_AUDIT_FIELDS = {
    "api_key",
    "apikey",
    "api_key_hash",
    "authorization",
    "cookie",
    "hash",
    "key_hash",
    "password",
    "raw_key",
    "secret",
    "token",
}


def _audit_value(value: Any, depth: int = 0):
    if depth > 4:
        return "[truncated]"
    if isinstance(value, dict):
        cleaned = {}
        for key, nested_value in value.items():
            normalized_key = str(key).strip().lower().replace("-", "_")
            if normalized_key in SENSITIVE_AUDIT_FIELDS or normalized_key.endswith("_hash") or any(
                marker in normalized_key
                for marker in ("api_key", "authorization", "cookie", "password", "secret", "token")
            ):
                continue
            cleaned[str(key)] = _audit_value(nested_value, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple, set)):
        return [_audit_value(item, depth + 1) for item in list(value)[:100]]
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value[:1000] if isinstance(value, str) else value
    return str(value)[:1000]


def build_audit_event(
    deps: dict[str, Any],
    event_type: str,
    *,
    course: dict[str, Any] | None = None,
    target_type: str | None = None,
    target_id: Any = None,
    changes: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
):
    """Capture the original actor/time before a change, without writing yet."""
    normalized_event = str(event_type).strip().lower()
    if normalized_event not in ALLOWED_AUDIT_EVENTS:
        raise ValueError(f"Unsupported audit event: {normalized_event}")

    identity = deps["require_requester_identity"]()
    if identity[0] is None:
        raise RuntimeError("An authenticated actor is required for audit events.")
    email, _ = identity
    actor_id = deps["_resolve_requester_user_id"](email)
    normalize_str = deps["normalize_str"]
    course_record = course if isinstance(course, dict) else {}
    normalized_target_type = normalize_str(target_type).lower()
    normalized_target_id = normalize_str(str(target_id) if target_id is not None else "").lower()
    group_id = normalized_target_id if normalized_target_type == "group" else ""

    event_metadata = _audit_value(metadata or {})
    event_metadata.update({
        "path": request.path,
        "actor_id": actor_id or email,
        "actor_email": email,
        "target_type": normalized_target_type or None,
        "target_id": normalized_target_id or None,
    })
    if changes:
        event_metadata["changes"] = _audit_value(changes)

    document = {
        "_id": ObjectId(),
        "u_id": actor_id or email,
        "c_id": normalize_str(course_record.get("code")),
        "course_id": course_record.get("id"),
        "event_type": normalized_event,
        "group_id": group_id or None,
        "group_name": None,
        "is_group_member": bool(group_id),
        "meta": event_metadata,
        "created": datetime.now(timezone.utc).isoformat(),
    }
    return document


def record_audit_event(deps, event_type, **kwargs):
    document = build_audit_event(deps, event_type, **kwargs)
    deps["api_history"].insert_one(document)
    return document


def stage_course_audit(before, after, events):
    """Append to the owning document in the same write as the mutation."""
    pending = list(before.get(PENDING_COURSE_AUDIT, [])) + events
    if len(pending) > MAX_PENDING_COURSE_EVENTS:
        raise AuditBacklogFull("Audit backlog must be delivered before further edits.")
    if pending:
        after[PENDING_COURSE_AUDIT] = pending


def flush_course_audit(deps, course_object_id):
    return flush_audit(deps, deps["courses"], course_object_id)


def flush_audit(deps, collection, document_id):
    """Idempotently copy durable events, then CAS-clear only the copied batch.

    No worker/queue service is needed: group requests and audit reads retry
    delivery. A crash or uncertain insert outcome leaves the original event ID
    on the source document, so the next attempt cannot create a duplicate or lose it.
    """
    try:
        for _ in range(3):
            course = collection.find_one({"_id": document_id})
            pending = (course or {}).get(PENDING_COURSE_AUDIT, [])
            if not pending and not (course or {}).get("removed_at"):
                return True
            for event in pending:
                try:
                    deps["api_history"].insert_one(dict(event))
                except (DuplicateKeyError, MongitaDuplicateKeyError):
                    if deps["api_history"].find_one({"_id": event["_id"]}) != event:
                        raise
            guard = {"_id": document_id, PENDING_COURSE_AUDIT: {"$eq": course.get(PENDING_COURSE_AUDIT)}}
            if collection.name == "whitelist_users" and course.get("removed_at"):
                # Delete only after verifying delivery, without a clear/delete crash window.
                guard["removed_at"] = course["removed_at"]
                if collection.delete_many(guard).deleted_count:
                    return True
            elif collection.update_one(guard, {"$set": {PENDING_COURSE_AUDIT: []}}).matched_count:
                return True
        return False  # Concurrent append: leave remaining events for retry.
    except Exception as error:
        deps["logger"].warning("audit.delivery_pending error_type=%s", type(error).__name__)
        return False


def audited_update(deps, collection, before, changes, event):
    """Commit a small patch and its audit record together, never a stale replacement."""
    patch = dict(changes)
    stage_course_audit(before, patch, [event])
    guard = {"_id": before["_id"]}
    if collection.name == "api_keys":
        from backend.course_actions import key_guard
        guard.update(key_guard(before))
    guard.update({field: {"$eq": before.get(field)} for field in patch})
    if not collection.update_one(guard, {"$set": patch}).matched_count:
        raise AuditConflict()
    flush_audit(deps, collection, before["_id"])


class AuditConflict(Exception):
    pass


AUDITED_COLLECTIONS = ("courses", "users", "whitelist_users", "api_keys")


def pending_documents(collection):
    if isinstance(collection, MongitaCollection):
        return (row for row in collection.find({}) if row.get(PENDING_COURSE_AUDIT))
    return collection.find({"_pending_audit_events.0": {"$exists": True}},
                           {PENDING_COURSE_AUDIT: 1})


def audit_backlog(db, *, apply=False):
    """Only replay events already embedded by the application; never recreate mutations."""
    import logging
    deps = {"api_history": db["api_history"], "logger": logging.getLogger("audit")}
    result = {}
    for name in AUDITED_COLLECTIONS:
        collection = db[name]
        if apply:
            for row in pending_documents(collection):
                flush_audit(deps, collection, row["_id"])
        result[name] = sum(len(row[PENDING_COURSE_AUDIT]) for row in pending_documents(collection))
    return result


AUDIT_EXPORT_BYTES = 32 * 1024 * 1024


class AuditExportTooLarge(Exception):
    pass


def _audit_people(deps, batch):
    normalize = deps["normalize_str"]
    identifiers = {normalize(row.get("u_id")).lower() for row in batch} - {""}
    if not identifiers:
        return {}
    ids = sorted(identifiers)
    lookup = [*ids, *(ObjectId(value) for value in ids if ObjectId.is_valid(value))]
    query = {"$or": [{"id": {"$in": ids}}, {"email": {"$in": ids}}, {"_id": {"$in": lookup}}]}
    projection = {field: 1 for field in ("id", "email", "first_name", "last_name", "role", "is_admin")}
    people = {}
    for collection in (deps["users"], deps["whitelist_users"]):
        if isinstance(collection, MongitaCollection):
            records = collection.find({})
        else:
            records = collection.find(query, projection)
        for person in records:
            for field in ("id", "email", "_id"):
                identifier = str(person.get(field) or "").strip().lower()
                if identifier in identifiers:
                    people[identifier] = person
    return people


def _audit_candidates(collection, action, course, date_from, date_to):
    query = {}
    if not isinstance(collection, MongitaCollection):
        if date_from or date_to:
            query["created"] = {}
            if date_from:
                query["created"]["$gte"] = date_from
            if date_to:
                query["created"]["$lt"] = date_to + "\uffff"
        if action:
            # Match the small indexed vocabulary, including historical labels.
            actions = [name for name in collection.distinct("event_type")
                       if isinstance(name, str) and action in name.lower()]
            if not actions:
                return
            query["event_type"] = {"$in": actions}
        if course and len(course) <= 256:
            query["c_id"] = re.compile(re.escape(course), re.IGNORECASE)
    for row in collection.find(query):
        created = str(row.get("created") or "")[:10]
        if (date_from and created < date_from) or (date_to and created > date_to):
            continue
        if action not in str(row.get("event_type") or "").lower():
            continue
        if course not in str(row.get("c_id") or "").lower():
            continue
        yield row


def _audit_rows(deps: dict[str, Any], *, export_limit=None):
    api_history = deps["api_history"]
    normalize_str = deps["normalize_str"]
    _serialize_value = deps["_serialize_value"]

    for name in AUDITED_COLLECTIONS:
        for row in pending_documents(deps[name]):
            flush_audit(deps, deps[name], row["_id"])

    search = normalize_str(request.args.get("search")).lower()
    role = normalize_str(request.args.get("role")).lower()
    course = normalize_str(request.args.get("course")).lower()
    action = normalize_str(request.args.get("action")).lower()
    date_from = normalize_str(request.args.get("date_from"))
    date_to = normalize_str(request.args.get("date_to"))
    candidates = _audit_candidates(api_history, action, course, date_from, date_to)
    size = 0
    rows = []
    while True:
        batch_size = min(200, export_limit + 1 - len(rows)) if export_limit else 200
        batch = [_serialize_value(row) for row in islice(candidates, batch_size)]
        if not batch:
            break
        people = _audit_people(deps, batch)
        for row in batch:
            identifier = normalize_str(row.get("u_id")).lower()
            person = people.get(identifier, {})
            name = " ".join(normalize_str(person.get(k)) for k in ("first_name", "last_name")).strip()
            row["user_email"] = normalize_str(person.get("email")).lower() or identifier
            row["user_name"] = name or row["user_email"] or "Unknown user"
            stored_role = normalize_str(person.get("role")).lower()
            row["user_role"] = stored_role if stored_role in {"student", "instructor", "admin"} else (
                "admin" if person.get("is_admin") else "student")
            if role and row["user_role"] != role:
                continue
            if search and search not in " ".join(normalize_str(row.get(k)) for k in (
                    "user_name", "user_email", "c_id", "event_type")).lower():
                continue
            if export_limit:
                size += len(json.dumps(row, ensure_ascii=False, default=str).encode("utf-8"))
                if size > AUDIT_EXPORT_BYTES:
                    raise AuditExportTooLarge()
            rows.append(row)
        if export_limit and len(rows) > export_limit:
            break

    rows.sort(key=lambda item: normalize_str(item.get("created")), reverse=True)
    return rows


def get_audit_logs(deps: dict[str, Any]):
    ok, _ = deps["require_admin"]()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403
    rows = _audit_rows(deps)
    return jsonify(rows)


AUDIT_EXPORT_LIMIT = 10_000
AUDIT_EXPORT_COLUMNS = (
    "created",
    "event_type",
    "user_name",
    "user_email",
    "user_role",
    "course_id",
    "c_id",
    "group_id",
    "meta",
)


def _csv_safe(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        rendered = str(value)
    return f"'{rendered}" if rendered.startswith(("=", "+", "-", "@")) else rendered


def get_audit_export(deps: dict[str, Any]):
    ok, _ = deps["require_admin"]()
    if not ok:
        return jsonify({"error": "Admin access is required."}), 403
    export_format = (request.args.get("format") or "csv").strip().lower()
    if export_format not in {"json", "csv"}:
        return jsonify({"error": "format must be json or csv."}), 400
    raw_limit = (request.args.get("limit") or str(AUDIT_EXPORT_LIMIT)).strip()
    try:
        limit = int(raw_limit)
    except ValueError:
        return jsonify({"error": "limit must be an integer."}), 400
    if limit < 1 or limit > AUDIT_EXPORT_LIMIT:
        return jsonify({"error": f"limit must be between 1 and {AUDIT_EXPORT_LIMIT}."}), 400

    try:
        rows = _audit_rows(deps, export_limit=limit)
    except AuditExportTooLarge:
        return jsonify({"error": "Export content is too large. Choose a shorter date range or add filters."}), 413
    if len(rows) > limit:
        return jsonify({
            "error": (
                f"This export exceeds the {limit:,}-row limit. "
                "Choose a shorter date range or add filters."
            )
        }), 413
    try:
        record_audit_event(
            deps,
            "audit-export",
            target_type="audit-log",
            target_id="filtered",
            metadata={"format": export_format, "row_count": len(rows)},
        )
    except Exception as error:
        deps["logger"].error("audit.export_audit_failed error_type=%s", type(error).__name__)
        return jsonify({"error": "Export audit unavailable. Try again shortly."}), 503

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"rocky-audit-{stamp}.{export_format}"
    if export_format == "json":
        return Response(
            json.dumps({
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "count": len(rows),
                "records": rows,
            }, ensure_ascii=False, indent=2),
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=AUDIT_EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows({key: _csv_safe(value) for key, value in row.items()} for row in rows)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
