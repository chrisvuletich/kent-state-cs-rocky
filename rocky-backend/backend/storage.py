from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from mongita import MongitaClientDisk, MongitaClientMemory
from mongita.collection import Collection as MongitaCollection
from pymongo import MongoClient
from rocky_common.indexes import backend_indexes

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


def ensure_indexes(collections: Collections) -> None:
    for name, keys, options in backend_indexes():
        collection = getattr(collections, name)
        try:
            collection.create_index(keys, **options)
        except Exception:
            if isinstance(collection, MongitaCollection):
                continue  # Local Mongita does not support all MongoDB index options.
            kind = "unique " if options.get("unique") else ""
            raise RuntimeError(f"Required {kind}index unavailable on {name}: {keys}") from None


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
        client = MongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=5000)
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
