"""MongoDB index contracts shared by both services and the read-only preflight."""
from time import monotonic


def policy_indexes():
    # Required even for API-only installations: key authorization reads current policy.
    yield "courses", [("id", 1)], dict(name="unique_course_id", unique=True)
    yield "users", [("id", 1)], dict(name="unique_user_id", unique=True)
    yield "users", [("email", 1)], dict(name="unique_email", unique=True)
    yield "api_keys", [("course_id", 1), ("owner_type", 1), ("owner_id", 1), ("slot_index", 1)], dict(
        unique=True,
        partialFilterExpression={"course_id": {"$exists": True}},
    )
    yield "api_keys", [("hash", 1)], dict(
        unique=True,
        partialFilterExpression={"hash": {"$exists": True, "$gt": ""}},
    )
    yield "api_keys", [("key_id", 1)], dict(
        unique=True,
        partialFilterExpression={"key_id": {"$exists": True, "$gt": ""}},
    )


def open_interaction_index():
    # Both services read open requests, regardless of startup order.
    return "telemetry_interactions", [("state", 1), ("received_at", 1)], dict(name="telemetry_state_received_at")


def backend_indexes():
    yield from policy_indexes()
    yield open_interaction_index()
    yield "maintenance_locks", [("expires_at", 1)], dict(name="abandoned_account_edits", expireAfterSeconds=0)
    yield "api_history", [("course_id", 1)], {}
    yield "api_history", [("created", -1)], {}
    yield "api_history", [("event_type", 1), ("created", -1)], {}
    for collection in ("courses", "users", "whitelist_users", "api_keys"):
        # Audit reads only need documents with a nonempty delivery backlog.
        yield collection, [("_pending_audit_events.0", 1)], dict(
            name="pending_audit_delivery",
            partialFilterExpression={"_pending_audit_events.0": {"$exists": True}},
        )
    for field in ("members.id", "members.email", "instructor_id", "instructor_email", "ta_ids", "ta_emails"):
        yield "courses", [(field, 1)], {}
    yield "api_keys", [("owner_id", 1)], {}
    yield "whitelist_users", [("email", 1)], dict(name="unique_email", unique=True)
    yield "whitelist_users", [("id", 1)], {}
    yield "telemetry_interactions", [("actor.email", 1)], {}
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
    yield "api_keys", [("c_id", 1), ("owner_type", 1), ("owner_id", 1), ("slot_index", 1)], dict(
        unique=True,
        partialFilterExpression={"c_id": {"$exists": True}},
    )
    yield "api_keys", [("key_scope", 1), ("owner_type", 1), ("owner_id", 1), ("key_name", 1)], dict(
        unique=True,
        partialFilterExpression={"key_scope": "user-default"},
    )


def chat_indexes():
    yield from policy_indexes()
    yield "conversations", [("conversation_id", 1), ("user_id", 1)], {"unique": True}
    yield "conversations", [("user_id", 1), ("updated_at", -1)], {}
    yield "messages", [("conversation_id", 1), ("user_id", 1), ("created_at", 1), ("_id", 1)], {}
    # Generation skips failed and pending turns; full views/exports use the index above.
    yield "messages", [("conversation_id", 1), ("user_id", 1), ("status", 1),
                       ("created_at", 1), ("_id", 1)], {}
    yield "responses", [("response_id", 1), ("owner_scope", 1)], {"unique": True}


def api_indexes():
    yield from chat_indexes()
    yield open_interaction_index()
    yield "telemetry_interactions", [("credential.key_id", 1), ("received_at", -1)], {}
    yield "rate_limit_windows", [("expires_at", 1)], {"expireAfterSeconds": 0}


def required_indexes():
    yield from backend_indexes()
    for spec in api_indexes():
        if spec not in backend_indexes():
            yield spec


def missing_indexes(db, specs=None):
    indexes = {}
    for name, fields, options in (required_indexes() if specs is None else specs):
        if name not in indexes:
            indexes[name] = list(db[name].list_indexes())
        if not any(
            list(index["key"].items()) == fields
            and not index.get("hidden") and not index.get("sparse") and not index.get("collation")
            and all(index.get(k) == options.get(k)
                    for k in ("partialFilterExpression", "expireAfterSeconds"))
            and bool(index.get("unique")) == bool(options.get("unique"))
            for index in indexes[name]
        ):
            yield name, fields


class IndexReadiness:
    """Amortize catalog reads across capability probes. Never cache account decisions or failures."""
    def __init__(self, specs):
        self.specs = specs
        self.database = None
        self.valid_until = 0

    def check(self, db):
        now = monotonic()
        if self.database is db and now < self.valid_until:
            return True
        if next(missing_indexes(db, self.specs()), None) is not None:
            return False
        self.database = db
        self.valid_until = now + 30
        return True
