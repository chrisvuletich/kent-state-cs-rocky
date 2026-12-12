from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from mongita import MongitaClientDisk, MongitaClientMemory
from pymongo import MongoClient
from pymongo.collection import Collection

from .config import Settings


@dataclass
class Collections:
    users: any
    whitelist_users: any
    courses: any
    api_keys: any
    api_history: any
    telemetry_interactions: any
    telemetry_current: any
    telemetry_hardware: any
    conversations: any
    messages: any
    responses: any
    counters: any
    maintenance_locks: any


def collections_from_db(db) -> Collections:
    return Collections(
        users=db["users"],
        whitelist_users=db["whitelist_users"],
        courses=db["courses"],
        api_keys=db["api_keys"],
        api_history=db["api_history"],
        telemetry_interactions=db["telemetry_interactions"],
        telemetry_current=db["telemetry_current"],
        telemetry_hardware=db["telemetry_hardware"],
        conversations=db["conversations"],
        messages=db["messages"],
        responses=db["responses"],
        counters=db["counters"],
        maintenance_locks=db["maintenance_locks"],
    )


def _create_index(collection, keys, **kwargs) -> None:
    try:
        collection.create_index(keys, **kwargs)
    except Exception:
        if isinstance(collection, Collection) and kwargs.get("unique"):
            raise RuntimeError(f"Required unique index unavailable on {collection.name}") from None
        # Index support varies between MongoDB and the local Mongita fallback.
        pass


def backend_indexes():
    """Shared definitions for startup and non-mutating index inspection."""
    # Current-policy authorization performs these point lookups on each request.
    yield "maintenance_locks", [("expires_at", 1)], dict(name="abandoned_account_edits", expireAfterSeconds=0)
    yield "api_history", [("course_id", 1)], {}
    for field in ("members.id", "members.email", "instructor_id", "instructor_email", "ta_ids", "ta_emails"):
        yield "courses", [(field, 1)], {}
    yield "api_keys", [("owner_id", 1)], {}
    yield "courses", [("id", 1)], dict(name="unique_course_id", unique=True)
    yield "users", [("id", 1)], dict(name="unique_user_id", unique=True)
    for name in ("users", "whitelist_users"):
        yield name, [("email", 1)], dict(name="unique_email", unique=True)
    yield "telemetry_interactions", [("received_at", -1)], dict(
        name="telemetry_received_at",
    )
    yield "telemetry_interactions", [("operation", 1), ("received_at", -1)], dict(
        name="telemetry_operation_received_at",
    )
    yield "telemetry_interactions", [("actor.user_id", 1), ("received_at", -1)], dict(
        name="telemetry_actor_received_at",
    )
    yield "telemetry_interactions", [("course.course_id", 1), ("received_at", -1)], dict(
        name="telemetry_course_received_at",
    )
    yield "telemetry_interactions", [("outcome", 1), ("received_at", -1)], dict(
        name="telemetry_outcome_received_at",
    )
    yield "telemetry_interactions", [("review.status", 1), ("received_at", -1)], dict(
        name="telemetry_review_status_received_at",
    )
    yield "telemetry_interactions", [("review.flagged", 1), ("received_at", -1)], dict(
        name="telemetry_review_received_at",
    )
    yield "telemetry_hardware", [("sampled_at", -1)], dict(
        name="telemetry_hardware_sampled_at",
    )
    yield "telemetry_hardware", [("expires_at", 1)], dict(
        name="telemetry_hardware_expiry",
        expireAfterSeconds=0,
    )
    yield "api_keys", [("course_id", 1), ("owner_type", 1), ("owner_id", 1), ("slot_index", 1)], dict(
        unique=True,
        partialFilterExpression={"course_id": {"$exists": True}},
    )
    yield "api_keys", [("c_id", 1), ("owner_type", 1), ("owner_id", 1), ("slot_index", 1)], dict(
        unique=True,
        partialFilterExpression={"c_id": {"$exists": True}},
    )
    yield "api_keys", [("hash", 1)], dict(
        unique=True,
        partialFilterExpression={"hash": {"$exists": True, "$gt": ""}},
    )
    yield "api_keys", [("key_id", 1)], dict(
        unique=True,
        partialFilterExpression={"key_id": {"$exists": True, "$gt": ""}},
    )
    yield "api_keys", [("key_scope", 1), ("owner_type", 1), ("owner_id", 1), ("key_name", 1)], dict(
        unique=True,
        partialFilterExpression={"key_scope": "user-default"},
    )


def ensure_indexes(collections: Collections) -> None:
    for name, keys, options in backend_indexes():
        _create_index(getattr(collections, name), keys, **options)


def inspection_client(settings: Settings):
    """No application startup, directory creation, or index provisioning."""
    if settings.db_backend == "mongodb" and settings.mongodb_uri:
        return MongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000)
    if settings.db_backend == "mongita" and Path(settings.mongita_path).is_dir():
        return MongitaClientDisk(settings.mongita_path)
    raise RuntimeError("Inspection requires an existing database configuration.")


def build_collections(settings: Settings) -> Collections:
    if settings.db_backend == "mongodb" or settings.app_env == "production":
        if not settings.mongodb_uri:
            raise RuntimeError("ROCKY_MONGODB_URI is required for the MongoDB backend")
        client = MongoClient(settings.mongodb_uri)
        db = client[settings.db_name]
        collections = collections_from_db(db)
        ensure_indexes(collections)
        return collections

    if settings.db_backend != "mongita":
        raise RuntimeError(
            f"Unsupported ROCKY_DB_BACKEND value: {settings.db_backend!r}. "
            "Expected 'mongodb' or 'mongita'."
        )

    Path(settings.mongita_path).mkdir(parents=True, exist_ok=True)
    client = MongitaClientDisk(settings.mongita_path)
    db = client[settings.db_name]
    collections = collections_from_db(db)
    ensure_indexes(collections)
    return collections


def build_in_memory_collections(db_name: str = "rocky_test_db") -> Collections:
    client = MongitaClientMemory()
    db = client[db_name]
    collections = collections_from_db(db)
    ensure_indexes(collections)
    return collections
