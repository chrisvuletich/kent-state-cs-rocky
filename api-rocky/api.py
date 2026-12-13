from __future__ import annotations

import base64
import binascii
import os
import hashlib
import hmac
import json
import math
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4
import time
import sys
from threading import Lock
from concurrent.futures import Future

from bson import ObjectId
from flask import Flask, g, request, jsonify, Response
from werkzeug.exceptions import BadRequest, HTTPException
import requests
import logging
from mongita import MongitaClientDisk
from dotenv import load_dotenv
from rate_limit import (
    FixedWindowRateLimiter,
    RATE_LIMIT_WINDOW_SECONDS,
    RateLimitDecision,
    RateLimitStoreUnavailable,
    ensure_rate_limit_ttl_index,
)
from telemetry import TelemetryStore, sanitize_model_metrics
from image_input import (
    ImageInputLimits,
    ImageInputValidationError,
    validate_image_inputs,
)
from granite_stream_client import (
    GRANITE_STREAM_HEARTBEAT,
    GraniteEventStream,
    GraniteStreamError,
    granite_http_error_kind,
    open_granite_stream,
)
from response_stream_contract import (
    response_tool_settings,
    SSE_CONTENT_TYPE,
    SSE_RESPONSE_HEADERS,
    build_stream_error_event,
    build_text_delta_event,
    build_text_stream_prefix,
    build_text_stream_suffix,
    encode_sse_event,
)

# MongoDB startup never falls back to a local database.
try:
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError
except Exception:  # pragma: no cover - optional dependency
    MongoClient = None
    PyMongoError = Exception


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
from rocky_common.course_keys import key_is_active
from rocky_common.indexes import IndexReadiness, api_indexes, chat_indexes
from rocky_common.telemetry_policy import queue_declined
from rocky_common.function_tools import ToolError, active_tools, compact, validated_calls
from rocky_common.tool_history import is_tool_item, validate_item, validate_sequence
from rocky_common.reasoning import (
    ReasoningError, default_efforts, ollama_think, requested_effort, supported_efforts,
)

SERVICE_ROOT = Path(__file__).resolve().parent
load_dotenv(REPOSITORY_ROOT / ".env", override=False)
load_dotenv(REPOSITORY_ROOT / ".env.local", override=True)
load_dotenv(SERVICE_ROOT / ".env", override=False)
load_dotenv(SERVICE_ROOT / ".env.local", override=True)


VALID_APP_ENVS = {"development", "testing", "production", "test"}
VALID_DB_BACKENDS = {"mongita", "mongodb"}
TEXT_BLOCK_TYPES = ("input_text", "output_text", "text")  # Also checked before validation.
PLACEHOLDER_PREFIXES = ("replace-with", "change-me", "changeme")


def _env_value(name, default=""):
    return os.getenv(name, str(default)).strip()


def _env_choice(name, default, choices):
    value = _env_value(name, default).lower() or default
    if value not in choices:
        expected = ", ".join(sorted(choices))
        raise RuntimeError(f"Invalid {name}: expected one of {expected}.")
    return value


def _env_bool(name, default):
    value = _env_value(name, "true" if default else "false").lower()
    if value == "true":
        return True
    if value == "false":
        return False
    raise RuntimeError(f"Invalid {name}: expected exactly true or false.")


def _env_int(name, default, minimum=None, maximum=None):
    raw_value = _env_value(name, default)
    try:
        value = int(raw_value)
    except ValueError as error:
        raise RuntimeError(f"Invalid {name}: expected an integer.") from error
    if minimum is not None and value < minimum:
        raise RuntimeError(f"Invalid {name}: must be at least {minimum}.")
    if maximum is not None and value > maximum:
        raise RuntimeError(f"Invalid {name}: must be at most {maximum}.")
    return value


def _env_float(name, default, minimum=None, allow_minimum=True):
    raw_value = _env_value(name, default)
    try:
        value = float(raw_value)
    except ValueError as error:
        raise RuntimeError(f"Invalid {name}: expected a number.") from error
    if not math.isfinite(value):
        raise RuntimeError(f"Invalid {name}: expected a finite number.")
    if minimum is not None and (
        value < minimum or (value == minimum and not allow_minimum)
    ):
        comparison = "at least" if allow_minimum else "greater than"
        raise RuntimeError(f"Invalid {name}: must be {comparison} {minimum}.")
    return value


def _env_http_url(name, default):
    value = _env_value(name, default)
    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
        parsed.port
    except ValueError:
        hostname = None
        parsed = None
    valid = bool(
        parsed
        and parsed.scheme in {"http", "https"}
        and parsed.netloc
        and hostname
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )
    if not valid:
        raise RuntimeError(
            f"Invalid {name}: expected an absolute http(s) URL without credentials, "
            "a query string, or a fragment."
        )
    return value


def _require_production_secret(name, value):
    is_placeholder = value.lower().startswith(PLACEHOLDER_PREFIXES)
    if len(value) < 32 or is_placeholder:
        raise RuntimeError(
            f"{name} must be a non-placeholder value of at least 32 characters in production."
        )


APP_ENV = _env_choice("ROCKY_APP_ENV", "development", VALID_APP_ENVS)
MAX_REQUEST_BYTES = _env_int(
    "ROCKY_MAX_REQUEST_BYTES", 512 * 1024, minimum=1
)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

CHAT_API_KEY_CONFIGURED = "ROCKY_CHAT_API_KEY" in os.environ and bool(os.getenv("ROCKY_CHAT_API_KEY", "").strip())
CHAT_API_KEY = os.getenv("ROCKY_CHAT_API_KEY", "").strip()
CHAT_SERVICE_OWNER_ID = os.getenv("ROCKY_CHAT_SERVICE_OWNER_ID", "rocky-chat-service@kent.edu").strip() or "rocky-chat-service@kent.edu"
CHAT_SERVICE_KEY_NAME = "rocky-chat-service"
GRANITE_URL = _env_http_url(
    "ROCKY_GRANITE_URL", "http://127.0.0.1:5002/generate"
)
INFERENCE_MODEL = os.getenv(
    "OLLAMA_MODEL",
    "gemma4:latest",
).strip() or "gemma4:latest"
PUBLIC_MODEL = os.getenv("ROCKY_PUBLIC_MODEL", INFERENCE_MODEL).strip() or INFERENCE_MODEL
CHAT_API_HOST = _env_value("ROCKY_CHAT_API_HOST", "127.0.0.1") or "127.0.0.1"
CHAT_API_PORT = _env_int("ROCKY_CHAT_API_PORT", 5003, minimum=1, maximum=65535)
GRANITE_TIMEOUT_SECONDS = _env_float(
    "ROCKY_GRANITE_TIMEOUT_SECONDS", 315, minimum=0, allow_minimum=False
)
GRANITE_OLLAMA_TIMEOUT_SECONDS = _env_float(
    "ROCKY_OLLAMA_TIMEOUT_SECONDS", 150, minimum=0, allow_minimum=False
)
GRANITE_QUEUE_WAIT_SECONDS = _env_float(
    "ROCKY_GRANITE_QUEUE_WAIT_SECONDS", 120, minimum=0
)
GRANITE_QUEUE_HEARTBEAT_SECONDS = _env_float(
    "ROCKY_GRANITE_QUEUE_HEARTBEAT_SECONDS", 10, minimum=0.1
)
GRANITE_MAX_CONCURRENT = _env_int(
    "ROCKY_GRANITE_MAX_CONCURRENT", 1, minimum=1
)
GRANITE_QUEUE_CAPACITY = _env_int(
    "ROCKY_GRANITE_QUEUE_CAPACITY", 12, minimum=0
)
GRANITE_QUEUE_MAX_PER_OWNER = _env_int(
    "ROCKY_GRANITE_QUEUE_MAX_PER_OWNER", 2, minimum=0
)
GRANITE_QUEUE_MAX_BYTES = _env_int(
    "ROCKY_GRANITE_QUEUE_MAX_BYTES", 64 * 1024 * 1024, minimum=0
)
GRANITE_TIMEOUT_MARGIN_SECONDS = 15
if GRANITE_TIMEOUT_SECONDS < (
    GRANITE_OLLAMA_TIMEOUT_SECONDS
    + GRANITE_QUEUE_WAIT_SECONDS
    + GRANITE_TIMEOUT_MARGIN_SECONDS
):
    raise RuntimeError(
        "ROCKY_GRANITE_TIMEOUT_SECONDS must cover "
        "ROCKY_GRANITE_QUEUE_WAIT_SECONDS plus "
        "ROCKY_OLLAMA_TIMEOUT_SECONDS and at least 15 seconds of margin."
    )
GRANITE_READY_URL = _env_http_url(
    "ROCKY_GRANITE_READY_URL",
    GRANITE_URL.rstrip("/").rsplit("/", 1)[0] + "/ready",
)
GRANITE_AUTH_TOKEN = os.getenv("ROCKY_GRANITE_TOKEN", "").strip()
INTERNAL_PROXY_SECRET = os.getenv("ROCKY_INTERNAL_PROXY_SECRET", "").strip()
MAX_OUTPUT_TOKENS = _env_int("ROCKY_MAX_OUTPUT_TOKENS", 8192, minimum=1)
MAX_IMAGE_OUTPUT_TOKENS = _env_int(
    "ROCKY_MAX_IMAGE_OUTPUT_TOKENS", 12288, minimum=1
)
MAX_CONTEXT_TOKENS = _env_int(
    "ROCKY_MAX_CONTEXT_TOKENS", 65536, minimum=1, maximum=65536
)
MAX_CONTEXT_CHARS = _env_int("ROCKY_MAX_CONTEXT_CHARS", 262144, minimum=1)
DEFAULT_REASONING_EFFORT = _env_choice(
    "ROCKY_DEFAULT_REASONING_EFFORT",
    "medium",
    default_efforts(INFERENCE_MODEL),
)
if MAX_IMAGE_OUTPUT_TOKENS < MAX_OUTPUT_TOKENS:
    raise RuntimeError(
        "ROCKY_MAX_IMAGE_OUTPUT_TOKENS must be at least "
        "ROCKY_MAX_OUTPUT_TOKENS."
    )
if MAX_IMAGE_OUTPUT_TOKENS > MAX_CONTEXT_TOKENS:
    raise RuntimeError(
        "ROCKY_MAX_IMAGE_OUTPUT_TOKENS must not exceed "
        "ROCKY_MAX_CONTEXT_TOKENS."
    )
ENABLE_STREAMING = _env_bool("ROCKY_ENABLE_STREAMING", False)
ENABLE_IMAGE_INPUT = _env_bool("ROCKY_ENABLE_IMAGE_INPUT", False)
MAX_IMAGES_PER_REQUEST = _env_int(
    "ROCKY_MAX_IMAGES_PER_REQUEST", 4, minimum=1, maximum=16
)
MAX_IMAGE_BYTES = _env_int(
    "ROCKY_MAX_IMAGE_BYTES", 4 * 1024 * 1024, minimum=1
)
MAX_IMAGE_TOTAL_BYTES = _env_int(
    "ROCKY_MAX_IMAGE_TOTAL_BYTES", 6 * 1024 * 1024, minimum=1
)
MAX_IMAGE_PIXELS = _env_int(
    "ROCKY_MAX_IMAGE_PIXELS", 20_000_000, minimum=1
)
MAX_IMAGE_TOTAL_PIXELS = _env_int(
    "ROCKY_MAX_IMAGE_TOTAL_PIXELS", 40_000_000, minimum=1
)
if MAX_IMAGE_TOTAL_BYTES < MAX_IMAGE_BYTES:
    raise RuntimeError(
        "ROCKY_MAX_IMAGE_TOTAL_BYTES must be at least ROCKY_MAX_IMAGE_BYTES."
    )
if MAX_IMAGE_TOTAL_PIXELS < MAX_IMAGE_PIXELS:
    raise RuntimeError(
        "ROCKY_MAX_IMAGE_TOTAL_PIXELS must be at least ROCKY_MAX_IMAGE_PIXELS."
    )
IMAGE_INPUT_LIMITS = ImageInputLimits(
    max_images=MAX_IMAGES_PER_REQUEST,
    max_image_bytes=MAX_IMAGE_BYTES,
    max_total_bytes=MAX_IMAGE_TOTAL_BYTES,
    max_pixels=MAX_IMAGE_PIXELS,
    max_total_pixels=MAX_IMAGE_TOTAL_PIXELS,
)
MINIMUM_IMAGE_REQUEST_BYTES = (
    4 * ((MAX_IMAGE_TOTAL_BYTES + 2) // 3)
    + MAX_CONTEXT_CHARS
    + 16 * 1024
)
if ENABLE_IMAGE_INPUT and MAX_REQUEST_BYTES < MINIMUM_IMAGE_REQUEST_BYTES:
    raise RuntimeError(
        "ROCKY_MAX_REQUEST_BYTES is too small for the configured image-input "
        f"budget; set it to at least {MINIMUM_IMAGE_REQUEST_BYTES}."
    )
RESPONSES_RATE_LIMIT_PER_MINUTE = _env_int(
    "ROCKY_RESPONSES_RATE_LIMIT_PER_MINUTE", 10, minimum=1
)
MODELS_RATE_LIMIT_PER_MINUTE = _env_int(
    "ROCKY_MODELS_RATE_LIMIT_PER_MINUTE", 120, minimum=1
)
READINESS_TIMEOUT_SECONDS = _env_float(
    "ROCKY_READINESS_TIMEOUT_SECONDS", 3, minimum=0, allow_minimum=False
)
REQUIRE_REQUEST_LOGGING = _env_bool(
    "ROCKY_REQUIRE_REQUEST_LOGGING",
    APP_ENV == "production",
)

if APP_ENV == "production":
    _require_production_secret("ROCKY_INTERNAL_PROXY_SECRET", INTERNAL_PROXY_SECRET)
    _require_production_secret("ROCKY_GRANITE_TOKEN", GRANITE_AUTH_TOKEN)
    if not REQUIRE_REQUEST_LOGGING:
        raise RuntimeError(
            "ROCKY_REQUIRE_REQUEST_LOGGING must be true in production."
        )

def resolve_mongita_path(value):
    configured_path = Path(str(value).strip() or ".rocky-data/mongita").expanduser()
    if not configured_path.is_absolute():
        configured_path = REPOSITORY_ROOT / configured_path
    return configured_path.resolve()


MONGITA_PATH = resolve_mongita_path(
    os.getenv("ROCKY_MONGITA_PATH", ".rocky-data/mongita")
)


api_keys_col = None
courses_col = None
users_col = None
conversations_col = None
messages_col = None
responses_col = None
telemetry_interactions_col = None
telemetry_current_col = None
telemetry_store = None
rate_limit_windows_col = None
rate_limiter = None
MONGITA_KEY_READ_REFRESH_ENABLED = False
api_index_readiness = IndexReadiness(api_indexes)

DEVELOPMENT_BYPASS_KEY_ID = "akid_local_development_bypass"


def normalize_api_key_value(key):
    return key.strip() if isinstance(key, str) else ""


def hash_api_key_value(key):
    normalized_key = normalize_api_key_value(key)
    if not normalized_key:
        return ""
    return hashlib.sha256(normalized_key.encode("utf-8")).hexdigest()


def generate_public_key_id():
    return f"akid_{uuid4().hex}"


def ensure_chat_service_api_key():
    if api_keys_col is None or not CHAT_API_KEY_CONFIGURED:
        return

    key_hash = hash_api_key_value(CHAT_API_KEY)
    if not key_hash:
        return

    now = datetime.now(timezone.utc).isoformat()
    try:
        existing = api_keys_col.find_one({"hash": key_hash})
        if existing is None:
            existing = api_keys_col.find_one(
                {
                    "owner_type": "service",
                    "owner_id": CHAT_SERVICE_OWNER_ID,
                    "key_scope": "service",
                    "key_name": CHAT_SERVICE_KEY_NAME,
                }
            )

        key_id = ""
        if isinstance(existing, dict) and isinstance(existing.get("key_id"), str):
            key_id = existing.get("key_id", "").strip()

        service_doc = {
            "key_id": key_id or generate_public_key_id(),
            "owner_type": "service",
            "owner_id": CHAT_SERVICE_OWNER_ID,
            "key_scope": "service",
            "key_name": CHAT_SERVICE_KEY_NAME,
            "slot_index": 0,
            "hash": key_hash,
            "is_active": True,
            "expire": None,
            "created": existing.get("created") if isinstance(existing, dict) and existing.get("created") else now,
            "updated_at": now,
        }

        if isinstance(existing, dict) and existing.get("_id") is not None:
            service_doc["_id"] = existing["_id"]
            api_keys_col.replace_one({"_id": existing["_id"]}, service_doc)
        else:
            api_keys_col.insert_one(service_doc)
    except Exception as exc:
        logging.warning(
            "Could not ensure chat service API key record. error_type=%s",
            type(exc).__name__,
        )


def ensure_chat_indexes():
    collections = {
        "api_keys": api_keys_col, "users": users_col, "courses": courses_col,
        "conversations": conversations_col, "messages": messages_col, "responses": responses_col,
    }
    for name, fields, options in chat_indexes():
        try:
            collections[name].create_index(fields, **options)
        except Exception:
            if DB_BACKEND != "mongita":
                raise RuntimeError(f"Required index unavailable on {name}: {fields}") from None


# Database configuration
DEFAULT_DB_BACKEND = (
    "mongodb"
    if APP_ENV == "production"
    else "mongita"
)
DB_BACKEND = _env_choice(
    "ROCKY_DB_BACKEND", DEFAULT_DB_BACKEND, VALID_DB_BACKENDS
)
if APP_ENV == "production" and DB_BACKEND != "mongodb":
    raise RuntimeError("ROCKY_DB_BACKEND must be mongodb in production.")
MONGODB_URI = os.getenv(
    "ROCKY_MONGODB_URI",
    ""
).strip()
DB_NAME = os.getenv("ROCKY_DB_NAME", "rocky_db").strip() or "rocky_db"

MONGODB_CONNECT_ATTEMPTS = _env_int(
    "ROCKY_MONGODB_CONNECT_ATTEMPTS", 10, minimum=1
)
MONGODB_RETRY_SECONDS = _env_float(
    "ROCKY_MONGODB_RETRY_SECONDS", 2, minimum=0
)


def initialize_database():
    global api_keys_col
    global courses_col, users_col
    global conversations_col
    global messages_col
    global responses_col
    global telemetry_interactions_col
    global telemetry_current_col
    global rate_limit_windows_col
    global MONGITA_KEY_READ_REFRESH_ENABLED

    MONGITA_KEY_READ_REFRESH_ENABLED = False

    if DB_BACKEND == "mongodb":
        if not MONGODB_URI:
            raise RuntimeError(
                "ROCKY_MONGODB_URI is required for the MongoDB backend."
            )
        if MongoClient is None:
            raise RuntimeError(
                "ROCKY_DB_BACKEND is set to mongodb, but PyMongo is unavailable."
            )

        for attempt in range(1, MONGODB_CONNECT_ATTEMPTS + 1):
            try:
                logging.info(
                    "Connecting to MongoDB database=%s "
                    "(attempt %s of %s)",
                    DB_NAME,
                    attempt,
                    MONGODB_CONNECT_ATTEMPTS,
                )

                mongo_client = MongoClient(
                    MONGODB_URI,
                    serverSelectionTimeoutMS=2000,
                )
                mongo_client.admin.command("ping")

                database = mongo_client[DB_NAME]

                api_keys_col = database["api_keys"]
                courses_col = database["courses"]
                users_col = database["users"]
                conversations_col = database["conversations"]
                messages_col = database["messages"]
                responses_col = database["responses"]
                telemetry_interactions_col = database["telemetry_interactions"]
                telemetry_current_col = database["telemetry_current"]
                rate_limit_windows_col = database["rate_limit_windows"]

                logging.info(
                    "Using MongoDB database=%s",
                    DB_NAME,
                )
                return

            except PyMongoError as exc:
                logging.warning(
                    "MongoDB connection attempt %s of %s failed. error_type=%s",
                    attempt,
                    MONGODB_CONNECT_ATTEMPTS,
                    type(exc).__name__,
                )

                if attempt < MONGODB_CONNECT_ATTEMPTS:
                    time.sleep(MONGODB_RETRY_SECONDS)

        raise RuntimeError(
            "MongoDB was unavailable after "
            f"{MONGODB_CONNECT_ATTEMPTS} attempts. "
            "Refusing to fall back to Mongita while "
            "ROCKY_DB_BACKEND=mongodb."
        )

    if DB_BACKEND == "mongita":
        logging.warning(
            "Using Mongita database at %s. "
            "This backend should only be used for local development.",
            MONGITA_PATH,
        )

        MONGITA_PATH.mkdir(parents=True, exist_ok=True)
        client = MongitaClientDisk(str(MONGITA_PATH))
        database = client[DB_NAME]

        api_keys_col = database["api_keys"]
        courses_col = database["courses"]
        users_col = database["users"]
        conversations_col = database["conversations"]
        messages_col = database["messages"]
        responses_col = database["responses"]
        telemetry_interactions_col = database["telemetry_interactions"]
        telemetry_current_col = database["telemetry_current"]
        rate_limit_windows_col = database["rate_limit_windows"]
        MONGITA_KEY_READ_REFRESH_ENABLED = True
        return

    raise RuntimeError(
        f"Unsupported ROCKY_DB_BACKEND value: {DB_BACKEND!r}. "
        "Expected 'mongodb' or 'mongita'."
    )


telemetry_enabled = _env_bool("ROCKY_TELEMETRY_ENABLED", True)
if APP_ENV == "production" and not telemetry_enabled:
    raise RuntimeError("ROCKY_TELEMETRY_ENABLED must be true in production.")


def should_skip_database_initialization_for_tests():
    skip_requested = os.getenv("ROCKY_TEST_SKIP_DATABASE_INIT","false").strip().lower() == "true"

    if not skip_requested:
        return False

    app_environment = os.getenv("ROCKY_APP_ENV","").strip().lower()

    if app_environment != "test":
        raise RuntimeError("Database initialization can only be skipped when ROCKY_APP_ENV=test")

    return True


def initialize_rate_limiter():
    """Initialize the shared limiter after the configured database is ready."""
    global rate_limiter

    if rate_limit_windows_col is None:
        raise RuntimeError("Rate-limit storage is unavailable.")

    if DB_BACKEND == "mongodb":
        ensure_rate_limit_ttl_index(rate_limit_windows_col)

    rate_limiter = FixedWindowRateLimiter(
        rate_limit_windows_col,
        cleanup_expired=DB_BACKEND == "mongita",
        logger=app.logger,
    )


DATABASE_INITIALIZATION_SKIPPED_FOR_TESTS = (
    should_skip_database_initialization_for_tests()
)

if not DATABASE_INITIALIZATION_SKIPPED_FOR_TESTS:
    initialize_database()
    ensure_chat_indexes()
    ensure_chat_service_api_key()
    initialize_rate_limiter()

    if telemetry_enabled:
        telemetry_store = TelemetryStore(
            telemetry_interactions_col,
            telemetry_current_col,
            logger=app.logger,
        )
        if not telemetry_store.ensure_indexes() and DB_BACKEND == "mongodb":
            raise RuntimeError("Required telemetry indexes or counters unavailable.")


def has_effective_user_prompt(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("input"), list):
        return False
    for item in payload["input"]:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if (
                    block.get("type") == "input_text"
                    and isinstance(block.get("text"), str)
                    and block["text"].strip()
                ):
                    return True
                if block.get("type") == "input_image":
                    return True
    return False


SENSITIVE_FIELD_NAMES = {
    "api-key",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "password",
    "secret",
    "token",
}


def is_sensitive_field_name(value):
    name = str(value).strip().lower().replace("-", "_")
    compact_name = name.replace("_", "")
    if name in {field.replace("-", "_") for field in SENSITIVE_FIELD_NAMES}:
        return True
    if name in {
        "access_token",
        "bearer_token",
        "client_secret",
        "current_password",
        "id_token",
        "new_password",
        "password_confirmation",
        "private_key",
        "proxy_authorization",
        "refresh_token",
        "set_cookie",
    }:
        return True
    if compact_name in {
        "accesstoken",
        "bearertoken",
        "clientsecret",
        "currentpassword",
        "idtoken",
        "newpassword",
        "passwordconfirmation",
        "privatekey",
        "proxyauthorization",
        "refreshtoken",
        "setcookie",
    }:
        return True
    return (
        name.endswith("_password")
        or name.startswith("password_")
        or name.endswith("_secret")
        or name.startswith("secret_")
        or name.endswith("_api_key")
        or name.endswith("_token")
        or compact_name.endswith("password")
        or compact_name.endswith("secret")
        or compact_name.endswith("apikey")
        or compact_name.endswith("token")
    )


def redact_tool_json(text, *, arguments):
    try:
        parsed = json.loads(text)
        if not isinstance(parsed, (dict, list)):
            return "[REDACTED]" if arguments else text
        # Decoding JSON inside a valid string can introduce lone surrogates.
        if not loggable_json(parsed):
            return "[REDACTED]"
        safe = redact_structured_secrets(parsed, tool_items=False)
        return compact(safe)
    except (ValueError, RecursionError):
        return "[REDACTED]" if arguments or text.lstrip().startswith(("{", "[")) else text


def redact_structured_secrets(value, *, tool_items=True):
    if isinstance(value, dict):
        safe = {}
        for key, item in value.items():
            if is_sensitive_field_name(key):
                item = "[REDACTED]"
            elif tool_items and isinstance(item, str) and (value.get("type"), key) in (
                ("function_call", "arguments"), ("function_call_output", "output"),
            ):
                item = redact_tool_json(item, arguments=key == "arguments")
            else:
                item = redact_structured_secrets(item, tool_items=tool_items)
            safe[str(key)] = item
        return safe
    if isinstance(value, list):
        return [redact_structured_secrets(item, tool_items=tool_items) for item in value]
    return value


def telemetry_model_input_record(value):
    """Keep model input inspectable without duplicating multi-megabyte images."""
    if isinstance(value, dict):
        summarized = {}
        is_image = value.get("type") == "input_image"
        for key, item in value.items():
            if is_image and key == "image_base64":
                summarized[key] = "[OMITTED: stored image payload]"
            else:
                summarized[str(key)] = telemetry_model_input_record(item)
        return redact_structured_secrets(summarized)
    if isinstance(value, list):
        return [telemetry_model_input_record(item) for item in value]
    return redact_structured_secrets(value)


def optional_text(value, limit=512):
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def telemetry_client_record():
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    # nginx appends the connection address to any client-supplied chain.
    remote_address = forwarded_for.rsplit(",", 1)[-1].strip() or request.remote_addr
    return {
        "remote_address": optional_text(remote_address, 128),
        "user_agent": optional_text(request.headers.get("User-Agent"), 512),
        "content_type": optional_text(request.content_type, 128),
        "content_length": request.content_length,
    }


def telemetry_request_record(payload=None, raw_body=None):
    body = redact_structured_secrets(payload) if isinstance(payload, dict) else None
    # Never stringify malformed objects or derive summaries from unredacted input.
    fields = body or {}

    def summary(name):
        value = fields.get(name)
        return optional_text(value, 256) if isinstance(value, str) else None

    malformed_body = None
    if body is None and isinstance(raw_body, (bytes, bytearray)):
        encoded = bytes(raw_body)
        malformed_body = {
            "omitted": True,
            "byte_length": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }
    record = {
        "body": body,
        "raw_body": None,
        "malformed_body": malformed_body,
        "model": summary("model"),
        "store": fields.get("store") if isinstance(fields.get("store"), bool) else None,
        "conversation_id": summary("conversation_id"),
        "previous_response_id": summary("previous_response_id"),
        "instructions_text": fields.get("instructions") if isinstance(fields.get("instructions"), str) else None,
        "input_text": extract_user_message_text(body) if body is not None else None,
        "parameters": {
            field: fields[field]
            for field in (
                "frequency_penalty",
                "max_output_tokens",
                "metadata",
                "presence_penalty",
                "temperature",
                "top_p",
            )
            if field in fields
        },
    }
    return record


def telemetry_identity_record(key_doc):
    owner_type = optional_text(key_doc.get("owner_type"), 64) or "person"
    owner_type = owner_type.lower()
    owner_id = optional_text(
        key_doc.get("owner_id") or key_doc.get("user_id") or key_doc.get("email"),
        512,
    )
    actor = {
        "user_id": None,
        "email": None,
        "name": None,
        "attribution": "group-key-only" if owner_type == "group" else "personal-key-owner",
    }
    source = "public_api"
    if is_trusted_web_key_doc(key_doc) and has_valid_internal_proxy_secret():
        context = get_forwarded_user_context()
        actor.update({
            "user_id": context.get("user_id"),
            "email": context.get("user_email"),
            "name": context.get("user_name"),
            "attribution": "trusted-web-session" if context.get("user_id") else "service-key-only",
        })
        source = "web_chat"
    elif owner_type != "group":
        actor.update({
            "user_id": optional_text(
                key_doc.get("_account_id") or key_doc.get("user_id") or key_doc.get("owner_id") or key_doc.get("email"),
                512,
            ),
            "email": optional_text(key_doc.get("email"), 512),
        })

    return {
        "source": source,
        "actor": actor,
        "credential": {
            "key_id": optional_text(key_doc.get("key_id"), 256),
            "owner_type": owner_type,
            "owner_id": owner_id,
            "key_name": optional_text(key_doc.get("key_name"), 128),
        },
        "course": {
            "course_id": key_doc.get("course_id") if isinstance(key_doc.get("course_id"), int) else None,
            "course_code": optional_text(key_doc.get("c_id"), 128),
            "group_id": owner_id if owner_type == "group" else None,
        },
    }


def telemetry_operation():
    if request.path == "/v1/models":
        return "models.list"
    if request.path == "/v1/responses":
        return "responses.create"
    return "unknown"


def begin_telemetry_interaction():
    request_id = f"req_{uuid4().hex}"
    started_monotonic_ns = time.monotonic_ns()
    fallback = {
        "request_id": request_id,
        "started_monotonic_ns": started_monotonic_ns,
        "current_counted": False,
        "persisted": False,
    }
    initial_record = {
        "operation": telemetry_operation(),
        "source": "unknown",
        "client": telemetry_client_record(),
        "content_available": True,
    }
    if telemetry_store is None:
        g.rocky_telemetry_interaction = fallback
        return fallback
    try:
        interaction = telemetry_store.record_received(
            request_id,
            record=initial_record,
            started_monotonic_ns=started_monotonic_ns,
        )
    except Exception as error:
        app.logger.warning(
            "telemetry.receive_unexpected_failure error_type=%s",
            type(error).__name__,
        )
        interaction = fallback
    g.rocky_telemetry_interaction = interaction
    return interaction


def enrich_telemetry_interaction(interaction, fields):
    if telemetry_store is None or not isinstance(interaction, dict):
        return False
    try:
        return telemetry_store.update_interaction(interaction, fields)
    except Exception as error:
        app.logger.warning(
            "telemetry.enrich_unexpected_failure error_type=%s",
            type(error).__name__,
        )
        return False


def finish_telemetry_interaction(
    interaction,
    outcome,
    model_metrics=None,
    *,
    response_payload=None,
    generated_text=None,
    http_status=None,
    error_stage=None,
    error_type=None,
    additional_fields=None,
):
    if telemetry_store is None or not isinstance(interaction, dict):
        return False
    response_record = {
        "body": redact_structured_secrets(response_payload) if isinstance(response_payload, dict) else None,
        "output_text": generated_text if generated_text is not None else (
            response_payload.get("output_text") if isinstance(response_payload, dict) else None
        ),
        "stop_reason": (model_metrics or {}).get("stop_reason"),
    }
    terminal_record = {
        "http_status": http_status,
        "error_stage": error_stage,
        "error_type": error_type,
        "response": response_record,
    }
    if isinstance(additional_fields, dict):
        terminal_record.update(additional_fields)
    # A bridge request can spend its entire lifetime in the queue. Only
    # attribute it to inference after admission (or a successful legacy reply).
    started = interaction.get("bridge_requested_at")
    queue = terminal_record.get("queue") or {}
    if started and not queue_declined(terminal_record) and (
        interaction.get("inference_started") or queue.get("status") in ("not_queued", "admitted")
        or outcome == "completed"
        or error_type == "max_output_tokens"
    ):
        terminal_record["inference_dispatched_at"] = started
    try:
        return telemetry_store.record_terminal(
            interaction,
            outcome,
            model_metrics=model_metrics,
            terminal_record=terminal_record,
        )
    except Exception as error:
        app.logger.warning(
            "telemetry.terminal_unexpected_failure error_type=%s",
            type(error).__name__,
        )
        return False


def record_stream_delivery(interaction, status):
    """Record whether a completed stream reached its terminal public event."""
    if telemetry_store is None or not isinstance(interaction, dict):
        return False
    try:
        return telemetry_store.record_delivery(interaction, status)
    except Exception as error:
        app.logger.warning(
            "telemetry.delivery_unexpected_failure error_type=%s",
            type(error).__name__,
        )
        return False


def model_error_status(error_type):
    return {"bad_request": 400, "busy": 503, "timeout": 504}.get(error_type, 502)


def api_error(message, *, error_type="invalid_request_error", param=None, code=None):
    error = {
        "message": message,
        "type": error_type,
        "param": param,
        "code": code,
    }
    return {"error": error}


def generation_policy_capabilities():
    """Return generation limits that must match the Granite bridge."""
    return {
        "default_reasoning_effort": DEFAULT_REASONING_EFFORT,
        "supported_reasoning_efforts": supported_efforts(INFERENCE_MODEL),
        "supports_buffered_function_calls": bool(supported_efforts(INFERENCE_MODEL)),
        "supports_function_call_outputs": bool(supported_efforts(INFERENCE_MODEL)),
        "supports_streaming_function_calls": bool(supported_efforts(INFERENCE_MODEL)) and ENABLE_STREAMING,
        "max_context_tokens": MAX_CONTEXT_TOKENS,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "max_image_output_tokens": MAX_IMAGE_OUTPUT_TOKENS,
    }


def model_capabilities():
    """Return the configured public model features advertised by Rocky."""
    return {
        **generation_policy_capabilities(),
        "max_context_characters": MAX_CONTEXT_CHARS,
        "max_images_per_request": MAX_IMAGES_PER_REQUEST,
        "max_image_bytes": MAX_IMAGE_BYTES,
        "max_image_total_bytes": MAX_IMAGE_TOTAL_BYTES,
        "max_image_pixels": MAX_IMAGE_PIXELS,
        "max_image_total_pixels": MAX_IMAGE_TOTAL_PIXELS,
        "supports_streaming": ENABLE_STREAMING,
        "supports_image_input": ENABLE_IMAGE_INPUT,
        "supports_previous_response_id": True,
        "supports_instructions": True,
        "model_dependent_parameters": ["frequency_penalty", "presence_penalty"],
    }


def image_limit_capabilities():
    """Return the exact image limits that Granite must enforce as well."""
    return {
        "max_images": MAX_IMAGES_PER_REQUEST,
        "max_image_bytes": MAX_IMAGE_BYTES,
        "max_total_bytes": MAX_IMAGE_TOTAL_BYTES,
        "max_pixels": MAX_IMAGE_PIXELS,
        "max_total_pixels": MAX_IMAGE_TOTAL_PIXELS,
    }


def granite_queue_snapshot(payload):
    if not isinstance(payload, dict):
        return None
    queue = payload.get("queue")
    fields = (
        "active_requests",
        "waiting_requests",
        "queued_bytes",
        "max_active_requests",
        "max_waiting_requests",
        "max_per_owner",
        "max_queued_bytes",
    )
    if not isinstance(queue, dict):
        return None
    snapshot = {}
    for field in fields:
        value = queue.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        snapshot[field] = value
    return snapshot


def expected_granite_queue_limits():
    return {
        "max_active_requests": GRANITE_MAX_CONCURRENT,
        "max_waiting_requests": GRANITE_QUEUE_CAPACITY,
        "max_per_owner": GRANITE_QUEUE_MAX_PER_OWNER,
        "max_queued_bytes": GRANITE_QUEUE_MAX_BYTES,
    }


def granite_queue_configuration_matches(snapshot):
    if not isinstance(snapshot, dict):
        return False
    return all(
        snapshot.get(name) == expected
        for name, expected in expected_granite_queue_limits().items()
    )


def expected_granite_timeout_snapshot():
    return {
        "ollama_request_seconds": GRANITE_OLLAMA_TIMEOUT_SECONDS,
        "queue_wait_seconds": GRANITE_QUEUE_WAIT_SECONDS,
        "heartbeat_seconds": GRANITE_QUEUE_HEARTBEAT_SECONDS,
    }


def granite_timeout_snapshot(payload):
    if not isinstance(payload, dict):
        return None
    timeouts = payload.get("timeouts")
    if not isinstance(timeouts, dict):
        return None
    snapshot = {}
    for field in expected_granite_timeout_snapshot():
        value = timeouts.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
            or (field != "queue_wait_seconds" and value == 0)
        ):
            return None
        snapshot[field] = value
    return snapshot


def telemetry_json(payload, status, interaction, headers=None):
    response = jsonify(payload)
    if isinstance(interaction, dict) and interaction.get("request_id"):
        request_id = interaction["request_id"]
        response.headers["x-request-id"] = request_id
        response.headers["X-Rocky-Request-Id"] = request_id
    if isinstance(headers, dict):
        for name, value in headers.items():
            response.headers[name] = str(value)
    return response, status


def terminal_telemetry_json(
    interaction,
    payload,
    status,
    outcome,
    *,
    model_metrics=None,
    generated_text=None,
    error_stage=None,
    error_type=None,
    additional_fields=None,
    headers=None,
    required_logging_failure_handler=None,
    required_logging_failure_fields=None,
):
    persisted = finish_telemetry_interaction(
        interaction,
        outcome,
        model_metrics,
        response_payload=payload,
        generated_text=generated_text,
        http_status=status,
        error_stage=error_stage,
        error_type=error_type,
        additional_fields=additional_fields,
    )
    if REQUIRE_REQUEST_LOGGING and not persisted:
        if required_logging_failure_handler is not None:
            try:
                required_logging_failure_handler()
            except Exception as error:
                app.logger.warning(
                    "telemetry.required_failure_compensation_failed "
                    "request_id=%s error_type=%s",
                    interaction.get("request_id"),
                    type(error).__name__,
                )
        failure_payload = api_error(
            "Request logging is unavailable.",
            error_type="server_error",
            code="request_logging_unavailable",
        )
        if isinstance(required_logging_failure_fields, dict):
            failure_payload.update(required_logging_failure_fields)
        return telemetry_json(
            failure_payload,
            503,
            interaction,
        )
    return telemetry_json(payload, status, interaction, headers=headers)


def rate_limit_key_doc(key_doc):
    """Return a credential only when it has the public ID used for limits."""
    if not isinstance(key_doc, dict):
        return None

    if optional_text(key_doc.get("key_id"), 256):
        return key_doc

    # Database-free route tests intentionally use synthetic key documents. This
    # seam cannot be enabled outside ROCKY_APP_ENV=test.
    if DATABASE_INITIALIZATION_SKIPPED_FOR_TESTS and rate_limiter is None:
        return key_doc

    return None


def rate_limit_response_headers(decision):
    """Return the request-limit headers supported by Rocky's RPM policy."""
    return {
        "x-ratelimit-limit-requests": str(decision.limit),
        "x-ratelimit-remaining-requests": str(decision.remaining_requests),
        "x-ratelimit-reset-requests": f"{decision.retry_after_seconds}s",
    }


@app.after_request
def attach_rate_limit_headers(response):
    decision = getattr(g, "rocky_rate_limit_decision", None)
    if isinstance(decision, RateLimitDecision):
        for name, value in rate_limit_response_headers(decision).items():
            response.headers[name] = value
    return response


def enforce_public_rate_limit(interaction, key_doc, *, operation, limit):
    """Consume one authenticated request and return an error response if blocked."""
    if rate_limiter is None and DATABASE_INITIALIZATION_SKIPPED_FOR_TESTS:
        return None

    try:
        decision: RateLimitDecision = rate_limiter.consume(
            key_id=key_doc.get("key_id"),
            operation=operation,
            limit=limit,
        )
    except (RateLimitStoreUnavailable, AttributeError, TypeError, ValueError) as error:
        app.logger.warning(
            "rate_limit.decision_failed request_id=%s operation=%s error_type=%s",
            interaction.get("request_id") if isinstance(interaction, dict) else None,
            operation,
            type(error).__name__,
        )
        return terminal_telemetry_json(
            interaction,
            api_error(
                "Rate limiting is temporarily unavailable.",
                error_type="server_error",
                code="rate_limit_unavailable",
            ),
            503,
            "failed",
            error_stage="rate_limit",
            error_type="rate_limit_unavailable",
        )

    g.rocky_rate_limit_decision = decision
    if decision.allowed:
        return None

    retry_after = decision.retry_after_seconds
    rate_limit_record = {
        "rate_limit": {
            "scope": "api_key",
            "operation": operation,
            "limit": decision.limit,
            "remaining_requests": decision.remaining_requests,
            "window_seconds": RATE_LIMIT_WINDOW_SECONDS,
            "retry_after_seconds": retry_after,
        }
    }
    return terminal_telemetry_json(
        interaction,
        api_error(
            "Rate limit reached for this API key. Please retry shortly.",
            error_type="rate_limit_error",
            code="rate_limit_exceeded",
        ),
        429,
        "rejected",
        error_stage="rate_limit",
        error_type="rate_limit_exceeded",
        additional_fields=rate_limit_record,
        headers={"Retry-After": str(retry_after)},
    )


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "api-rocky"}), 200


def fetch_granite_readiness():
    headers = {"X-Rocky-Granite-Token": GRANITE_AUTH_TOKEN} if GRANITE_AUTH_TOKEN else {}
    response = requests.get(GRANITE_READY_URL, headers=headers, timeout=READINESS_TIMEOUT_SECONDS)
    try:
        payload = response.json()
    except (TypeError, ValueError):
        payload = {}
    return response.status_code, payload if isinstance(payload, dict) else {}


def bridge_feature_report(bridge):
    caps = bridge.get("capabilities")
    caps = caps if isinstance(caps, dict) else {}
    generation = caps.get("generation")
    limits = caps.get("image_limits")
    generation = generation if isinstance(generation, dict) else None
    limits = limits if isinstance(limits, dict) else None
    streaming = caps.get("supports_streaming") is True
    images = caps.get("supports_image_input") is True
    generation_matches = generation == generation_policy_capabilities()
    limits_match = (isinstance(limits, dict) and all(type(v) is int for v in limits.values())
                    and limits == image_limit_capabilities())
    model = bridge.get("model")
    model = model.strip() if isinstance(model, str) and model.strip() else None
    return {
        "model": model,
        "matches": (model == INFERENCE_MODEL and generation_matches and (not ENABLE_STREAMING or streaming)
                    and (not ENABLE_IMAGE_INPUT or (images and limits_match))),
        "streaming": {"rocky_enabled": ENABLE_STREAMING, "granite_enabled": streaming},
        "image_input": {"rocky_enabled": ENABLE_IMAGE_INPUT, "granite_enabled": images, "limits_match": limits_match,
                        "rocky_limits": image_limit_capabilities(), "granite_limits": limits},
        "generation": {"configuration_matches": generation_matches, "rocky": generation_policy_capabilities(),
                       "granite": generation},
    }


# Only discovery uses this cache. /ready always probes the bridge directly.
DISCOVERY_TTL_SECONDS = 5
_discovery_lock = Lock()
_discovery_valid_until = 0.0
_discovery_inflight = None


def discovery_bridge_ready():
    global _discovery_valid_until, _discovery_inflight
    with _discovery_lock:
        if time.monotonic() < _discovery_valid_until:
            return True
        pending = _discovery_inflight
        if pending is None:
            _discovery_inflight = Future()
    if pending is not None:
        return pending.result()

    matched = False
    try:
        status, bridge = fetch_granite_readiness()
        matched = status == 200 and bridge_feature_report(bridge)["matches"]
    except requests.RequestException:
        pass
    finally:
        with _discovery_lock:
            if matched:
                _discovery_valid_until = time.monotonic() + DISCOVERY_TTL_SECONDS
            _discovery_inflight.set_result(matched)
            _discovery_inflight = None
    return matched


@app.route("/ready", methods=["GET"])
def ready():
    dependencies = {"database": False, "granite": False}
    features = bridge_feature_report({})
    granite_queue = None
    granite_queue_configuration_matches_expected = False
    granite_timeouts = None
    granite_timeouts_match = False
    try:
        if api_keys_col is not None:
            api_keys_col.find_one({"_id": "__rocky_readiness__"})
            dependencies["database"] = (
                APP_ENV != "production" or api_index_readiness.check(api_keys_col.database)
            )
            if not dependencies["database"]:
                app.logger.warning("readiness.api_indexes_unavailable")
    except Exception:
        app.logger.warning("readiness.database_unavailable")

    try:
        granite_status, granite_payload = fetch_granite_readiness()
        if isinstance(granite_payload, dict):
            granite_queue = granite_queue_snapshot(granite_payload)
            granite_queue_configuration_matches_expected = (
                granite_queue_configuration_matches(granite_queue)
            )
            granite_timeouts = granite_timeout_snapshot(granite_payload)
            granite_timeouts_match = (
                granite_timeouts == expected_granite_timeout_snapshot()
            )
            features = bridge_feature_report(granite_payload)
        dependencies["granite"] = (
            granite_status == 200
            and features["matches"]
            and granite_queue_configuration_matches_expected
            and granite_timeouts_match
        )
    except requests.RequestException:
        pass

    ready_now = all(dependencies.values())
    return jsonify({
        "ok": ready_now,
        "service": "api-rocky",
        "dependencies": dependencies,
        "capabilities": model_capabilities(),
        "models": {
            "public": PUBLIC_MODEL,
            "inference": INFERENCE_MODEL,
            "granite": features["model"],
        },
        "streaming": features["streaming"],
        "image_input": features["image_input"],
        "generation": features["generation"],
        "queue": granite_queue,
        "queue_configuration_matches": granite_queue_configuration_matches_expected,
        "timeouts": {
            "granite_client_seconds": GRANITE_TIMEOUT_SECONDS,
            "granite": granite_timeouts,
            "configuration_matches": granite_timeouts_match,
        },
    }), 200 if ready_now else 503


def request_key(interaction=None):
    """Keep a failed lookup distinct from a successful lookup with no match."""
    try:
        return get_key_doc(extract_bearer_api_key()), None
    except Exception as error:
        app.logger.warning(
            "auth.lookup_failed request_id=%s error_type=%s",
            (interaction or {}).get("request_id"), type(error).__name__,
        )
        message = "API key verification is temporarily unavailable."
        if interaction is None:  # Private conversation routes use a flat error.
            return None, (jsonify({"error": message}), 503)
        return None, terminal_telemetry_json(
            interaction, api_error(message, error_type="server_error", code="authentication_unavailable"),
            503, "failed", error_stage="authentication", error_type="authentication_unavailable",
        )


def authorize_public_request(interaction, *, oversized=False):
    """Attribute and charge a valid request once, even for malformed bodies."""
    key_doc, failure = request_key(interaction)
    if failure is not None:
        return None, failure

    invalid_proxy = (
        is_trusted_web_key_doc(key_doc)
        and forwarded_identity_headers_present()
        and not has_valid_internal_proxy_secret()
    ) or (is_service_key_doc(key_doc) and not is_trusted_web_request(key_doc))
    if not key_doc or invalid_proxy:
        if oversized:
            # No trusted identity to charge. Preserve the body-size error.
            return None, None
        code = "invalid_proxy_authentication" if invalid_proxy else "invalid_api_key"
        message = "Internal proxy authentication failed." if invalid_proxy else "Invalid API key"
        return None, terminal_telemetry_json(
            interaction, api_error(message, error_type="authentication_error", code=code),
            401, "rejected", error_stage="authentication", error_type=code,
        )

    key_doc = rate_limit_key_doc(key_doc)
    if not key_doc:
        return None, terminal_telemetry_json(
            interaction,
            api_error("Rate-limit identity is temporarily unavailable.",
                      error_type="server_error", code="rate_limit_identity_unavailable"),
            503, "failed", error_stage="rate_limit", error_type="rate_limit_identity_unavailable",
        )

    identity_logged = enrich_telemetry_interaction(interaction, telemetry_identity_record(key_doc))
    if REQUIRE_REQUEST_LOGGING and not identity_logged:
        return None, terminal_telemetry_json(
            interaction,
            api_error("Request logging is unavailable.",
                      error_type="server_error", code="request_logging_unavailable"),
            503, "failed", error_stage="telemetry", error_type="identity_persistence_failed",
        )

    operation = telemetry_operation()
    limit = (MODELS_RATE_LIMIT_PER_MINUTE if operation == "models.list"
             else RESPONSES_RATE_LIMIT_PER_MINUTE)
    return key_doc, enforce_public_rate_limit(interaction, key_doc, operation=operation, limit=limit)


def public_endpoint(view):
    """Own one interaction until the route returns JSON or hands off to SSE."""
    @wraps(view)
    def wrapped():
        interaction = begin_telemetry_interaction()
        if REQUIRE_REQUEST_LOGGING and not interaction.get("persisted"):
            return telemetry_json(
                api_error("Request logging is unavailable.",
                          error_type="server_error", code="request_logging_unavailable"),
                503, interaction,
            )
        try:
            return view(interaction)
        except BadRequest:
            return terminal_telemetry_json(
                interaction, api_error("Could not read request body.", code="invalid_request"),
                400, "rejected", error_stage="body", error_type="invalid_request",
            )
        except HTTPException:
            raise  # In particular, preserve the dedicated 413 handler.
        except Exception as error:
            # Don't let unexpected pre-stream failures strand a received record.
            app.logger.error(
                "api.request_failed request_id=%s error_type=%s",
                interaction.get("request_id"), type(error).__name__,
            )
            return terminal_telemetry_json(
                interaction, api_error("Internal server error.", error_type="server_error", code="internal_error"),
                500, "failed", error_stage="internal", error_type=type(error).__name__,
            )
        finally:
            if not interaction.get("stream_owns_turn"):
                release_web_turn(interaction)
    return wrapped


@app.route("/v1/models", methods=["GET"])
@public_endpoint
def list_models(interaction):
    _, failure = authorize_public_request(interaction)
    if failure is not None:
        return failure

    # Don't tell clients overrides work if only Rocky has been upgraded.
    if supported_efforts(INFERENCE_MODEL) and not discovery_bridge_ready():
        return terminal_telemetry_json(
            interaction,
            api_error("Model capabilities are temporarily unavailable.",
                      error_type="server_error", code="model_not_ready"),
            503, "failed", error_stage="granite", error_type="model_not_ready",
        )

    return terminal_telemetry_json(
        interaction,
        {
            "object": "list",
            "data": [{
                "id": PUBLIC_MODEL,
                "object": "model",
                "created": 0,
                "owned_by": "kent-state",
                "metadata": model_capabilities(),
            }],
        },
        200,
        "completed",
    )


@app.errorhandler(413)
def request_too_large(_error):
    interaction = getattr(g, "rocky_telemetry_interaction", None)
    if not isinstance(interaction, dict):
        interaction = begin_telemetry_interaction()

    if request.path == "/v1/responses":
        _, failure = authorize_public_request(interaction, oversized=True)
        if failure is not None:
            return failure

    payload = api_error(
        "Request body is too large.",
        error_type="invalid_request_error",
        code="request_too_large",
    )
    return terminal_telemetry_json(
        interaction,
        payload,
        413,
        "rejected",
        error_stage="body",
        error_type="request_too_large",
    )


def telemetry_model_fields(request_body, model_metrics, metadata=None):
    metrics = sanitize_model_metrics(model_metrics)
    input_tokens = metrics.get("prompt_eval_count", 0)
    output_tokens = metrics.get("eval_count", 0)
    performance = {
        "model_total_duration_ns": metrics.get("total_duration"),
        "model_load_duration_ns": metrics.get("load_duration"),
        "prompt_eval_duration_ns": metrics.get("prompt_eval_duration"),
        "generation_duration_ns": metrics.get("eval_duration"),
    }
    fields = {
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "input_bytes": metrics.get("model_input_bytes"),
            "output_bytes": metrics.get("model_output_bytes"),
        },
        "performance": performance,
        "model": {
            "public_model": PUBLIC_MODEL,
            "actual_model": metrics.get("actual_model") or INFERENCE_MODEL,
        },
    }
    if isinstance(metrics.get("queue"), dict):
        fields["queue"] = metrics["queue"]
    # Never persist arbitrary bridge metadata or treat a missing observation as false.
    if isinstance(metadata, dict):
        effort = metadata.get("effective_effort")
        observed = metadata.get("thinking_present")
        if effort in default_efforts(INFERENCE_MODEL) and isinstance(observed, bool):
            fields["reasoning"] = {
                "requested_effort": request_body.get("reasoning", {}).get("effort"),
                "effective_effort": effort,
                "ollama_think": ollama_think(INFERENCE_MODEL, effort),
                "thinking_present": observed,
            }
    return fields


@app.route("/v1/responses", methods=["POST"])
@public_endpoint
def rocky_api(interaction):
    raw_body = request.get_data(cache=True)
    request_body = parse_api_request()
    request_record = telemetry_request_record(request_body, raw_body=raw_body)
    request_logged = enrich_telemetry_interaction(
        interaction, {"request": request_record}
    )
    if REQUIRE_REQUEST_LOGGING and not request_logged:
        return terminal_telemetry_json(
            interaction,
            api_error(
                "Request logging is unavailable.",
                error_type="server_error",
                code="request_logging_unavailable",
            ),
            503,
            "failed",
            error_stage="telemetry",
            error_type="request_persistence_failed",
        )

    key_doc, failure = authorize_public_request(interaction)
    if failure is not None:
        return failure

    if request_body is None:
        return terminal_telemetry_json(
            interaction,
            api_error(
                "Expected a JSON object with valid Unicode, finite numbers, 64-bit integers and at most 64 levels of nesting.",
                param=None,
                code="invalid_json",
            ),
            400,
            "rejected",
            error_stage="body",
            error_type="invalid_json",
        )

    validated_images = []
    validation_error = validate_public_request(request_body, validated_images)
    if validation_error:
        return terminal_telemetry_json(
            interaction,
            api_error(
                validation_error["message"],
                param=validation_error.get("param"),
                code=validation_error.get("code"),
            ),
            400,
            "rejected",
            error_stage="validation",
            error_type="invalid_request",
        )

    trusted_web_request = is_trusted_web_request(key_doc)
    if request_body.get("conversation_id") and not trusted_web_request:
        return terminal_telemetry_json(
            interaction,
            api_error(
                "conversation_id is reserved for the built-in web chat. "
                "Use previous_response_id for API continuation.",
                param="conversation_id",
                code="unsupported_parameter",
            ),
            400,
            "rejected",
            error_stage="validation",
            error_type="invalid_request",
        )

    use_web_history = should_use_web_history(request_body, key_doc)
    if use_web_history and (active_tools(request_body, INFERENCE_MODEL) or
            (isinstance(request_body.get("input"), list) and any(map(is_tool_item, request_body["input"])))):
        return terminal_telemetry_json(
            interaction, api_error("Use the public API for function calls.", param="input", code="unsupported_parameter"),
            400, "rejected", error_stage="validation", error_type="invalid_request",
        )
    store_response = should_store_response(request_body)
    chat_user_context = None
    user_id = None
    user_message = None
    requested_conversation_id = request_body.get("conversation_id")
    previous_response_id = request_body.get("previous_response_id")
    history_messages = []
    owner_scope = response_owner_scope(key_doc)

    if use_web_history:
        chat_user_context = get_chat_user_context(key_doc)
        if not chat_user_context:
            return terminal_telemetry_json(
                interaction,
                api_error(
                    "Missing trusted chat user context.",
                    error_type="authentication_error",
                    code="missing_chat_user_context",
                ),
                400,
                "rejected",
                error_stage="authentication",
                error_type="missing_chat_user_context",
            )

        user_id = chat_user_context["user_id"]
        user_message = extract_user_message_text(request_body)
    elif previous_response_id:
        try:
            history_messages = load_response_context(previous_response_id, owner_scope)
        except Exception as error:
            return context_unavailable(interaction, error)
        if history_messages is None:
            return terminal_telemetry_json(
                interaction,
                api_error(
                    "Previous response not found.",
                    error_type="invalid_request_error",
                    param="previous_response_id",
                    code="response_not_found",
                ),
                404,
                "rejected",
                error_stage="conversation",
                error_type="response_not_found",
            )

    model_metrics = None
    conversation_id = None
    user_message_id = None
    assistant_message_id = None
    response_context_saved = False
    response_payload = None
    try:
        if use_web_history:
            conversation_id = get_or_create_conversation(
                user_id=user_id,
                conversation_id=requested_conversation_id,
                first_message=user_message,
                interaction=interaction,
                user_context=chat_user_context
            )
            if conversation_id is None:
                return terminal_telemetry_json(
                    interaction,
                    api_error(
                        "Conversation not found.",
                        param="conversation_id",
                        code="conversation_not_found",
                    ),
                    404,
                    "rejected",
                    error_stage="conversation",
                    error_type="conversation_not_found",
                )

            recent_messages = load_recent_messages(conversation_id, user_id)
            history_messages = messages_to_granite_input(recent_messages)

        (
            model_request,
            current_messages,
            omitted_history_count,
            retained_history,
        ) = build_granite_payload_with_context(
            request_body,
            history_messages=history_messages,
            validated_images=validated_images,
        )
        if model_request is None or not has_effective_user_prompt(model_request):
            return terminal_telemetry_json(
                interaction,
                api_error(
                    "input must contain at least one user message.",
                    param="input",
                    code="missing_required_parameter",
                ),
                400,
                "rejected",
                error_stage="validation",
                error_type="missing_message",
            )

        # An earlier image may have been removed by the history budget.
        if model_request["max_output_tokens"] > output_token_ceiling(model_request["input"]):
            return terminal_telemetry_json(
                interaction,
                api_error(f"max_output_tokens must be between 1 and {MAX_OUTPUT_TOKENS}.",
                          param="max_output_tokens", code="invalid_value"),
                400, "rejected", error_stage="validation", error_type="invalid_request",
            )

        if use_web_history and DB_BACKEND == "mongodb":
            try:
                load_retained_images(retained_history, conversation_id, user_id)
            except Exception as error:
                return context_unavailable(interaction, error)

        request_record["model_input"] = telemetry_model_input_record(model_request)
        request_record["image_inputs"] = [
            image.telemetry_record()
            for image in validated_images
        ]
        request_record["history_truncated_messages"] = omitted_history_count
        model_input_logged = enrich_telemetry_interaction(interaction, {"request": request_record})
        if REQUIRE_REQUEST_LOGGING and not model_input_logged:
            return terminal_telemetry_json(
                interaction,
                api_error(
                    "Request logging is unavailable.",
                    error_type="server_error",
                    code="request_logging_unavailable",
                ),
                503,
                "failed",
                error_stage="telemetry",
                error_type="model_input_persistence_failed",
            )

        if use_web_history:
            user_message_arguments = {
                "conversation_id": conversation_id,
                "user_id": user_id,
                "role": "user",
                "content": user_message,
                "user_context": chat_user_context,
                "status": "pending",
                "turn_id": interaction["request_id"],
            }
            current_user_images = latest_user_image_blocks(current_messages)
            if current_user_images:
                user_message_arguments["input_images"] = current_user_images
            user_message_id = save_message(
                **user_message_arguments,
            )

        stream_requested = request_body.get("stream") is True
        dispatch = request_ai_stream if stream_requested else request_ai
        interaction["bridge_requested_at"] = datetime.now(timezone.utc)
        response = dispatch(model_request, normalized=True, owner_tag=queue_owner_tag(key_doc))
        model_metrics = (
            response.get("_telemetry")
            if isinstance(response, dict)
            else None
        )
        if isinstance(response, dict) and response.get("error"):
            if user_message_id:
                update_message_status(
                    conversation_id,
                    user_id,
                    user_message_id,
                    "failed",
                )
            outcome = (
                "timed_out"
                if response.get("error_type") == "timeout"
                else "failed"
            )
            model_error_type = response.get("error_type") or "model_error"
            status = model_error_status(model_error_type)
            code_by_type = {
                "bad_request": "invalid_model_request",
                "busy": "model_busy",
                "timeout": "model_timeout",
                "network": "model_service_unavailable",
                "bad_response": "invalid_model_response",
            }
            error_payload = api_error(
                response["error"],
                error_type=(
                    "invalid_request_error"
                    if model_error_type == "bad_request"
                    else "server_error"
                ),
                code=code_by_type.get(model_error_type, "model_error"),
            )
            if conversation_id is not None:
                error_payload["conversation_id"] = conversation_id
                error_payload["message_stored"] = bool(user_message_id)
            return terminal_telemetry_json(
                interaction,
                error_payload,
                status,
                outcome,
                model_metrics=model_metrics,
                error_stage=(
                    "ollama"
                    if model_error_type in {"timeout", "network", "bad_response"}
                    else "granite"
                ),
                error_type=model_error_type,
                additional_fields=telemetry_model_fields(
                    request_body,
                    model_metrics,
                ),
                headers={"Retry-After": "2"} if model_error_type == "busy" else None,
            )

        if stream_requested:
            if not isinstance(response, GraniteEventStream):
                raise RuntimeError("Streaming model request returned an invalid result.")
            stream_response = public_streaming_response(
                granite_stream=response,
                request_body=request_body,
                interaction=interaction,
                current_messages=current_messages,
                retained_history=retained_history,
                store_response=store_response,
                owner_scope=owner_scope,
                use_web_history=use_web_history,
                conversation_id=conversation_id,
                user_id=user_id,
                user_message_id=user_message_id,
                chat_user_context=chat_user_context,
                previous_response_id=previous_response_id,
            )
            interaction["stream_owns_turn"] = True
            return stream_response

        assistant_reply = response["output_text"]
        incomplete = (model_metrics or {}).get("stop_reason") == "length"
        if use_web_history:
            renew_web_turn(interaction)
            update_message_status(
                conversation_id,
                user_id,
                user_message_id,
                "failed" if incomplete else "sent",
            )
            if assistant_reply.strip():
                assistant_message_id = save_message(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    role="assistant",
                    turn_id=interaction["request_id"],
                    content=assistant_reply,
                    model=response.get("model"),
                    user_context=chat_user_context,
                    status="failed" if incomplete else "sent",
                )

        response_payload = build_response_payload(
            assistant_reply,
            request_body,
            model_metrics,
        )
        append_response_calls(response_payload, response.get("tool_calls", []))
        if previous_response_id:
            response_payload["previous_response_id"] = previous_response_id
        if conversation_id is not None:
            response_payload["conversation_id"] = conversation_id

        if incomplete and use_web_history:
            response_payload["message_stored"] = bool(user_message_id)

        if store_response and not use_web_history:
            try:
                store_completed_response(response_payload, owner_scope, retained_history, current_messages)
            except Exception as error:
                return context_unavailable(
                    interaction, error, model_metrics=model_metrics, request_body=request_body,
                    generated_text=assistant_reply,
                )
            response_context_saved = True
    except ConversationBusy:
        if user_message_id:
            update_message_status(conversation_id, user_id, user_message_id, "failed")
        return terminal_telemetry_json(
            interaction,
            api_error("Another message is already in progress in this conversation. Try again shortly.",
                      param="conversation_id", code="conversation_busy"),
            409, "rejected", error_stage="conversation", error_type="conversation_busy",
        )
    except ContextLimitExceeded:
        return terminal_telemetry_json(
            interaction, api_error(
                "The pending function exchange and current input exceed the context limit. "
                "Shorten the results or start a new request.",
                param="input", code="input_too_large",
            ),
            400, "rejected", error_stage="validation", error_type="invalid_request",
        )
    except ToolError as error:
        return terminal_telemetry_json(
            interaction, api_error(str(error), param=error.param, code="invalid_value"),
            400, "rejected", error_stage="validation", error_type="invalid_request",
        )
    except Exception as error:
        for message_id in (user_message_id, assistant_message_id):
            if not message_id:
                continue
            try:
                update_message_status(
                    conversation_id,
                    user_id,
                    message_id,
                    "failed",
                )
            except Exception:
                app.logger.warning(
                    "chat.message_status_update_failed request_id=%s",
                    interaction.get("request_id"),
                )
        app.logger.error(
            "chat.request_failed request_id=%s error_type=%s",
            interaction.get("request_id"),
            type(error).__name__,
        )
        error_payload = api_error(
            "Internal server error.",
            error_type="server_error",
            code="internal_error",
        )
        if conversation_id is not None:
            error_payload["conversation_id"] = conversation_id
            error_payload["message_stored"] = bool(user_message_id)
        return terminal_telemetry_json(
            interaction,
            error_payload,
            500,
            "failed",
            model_metrics=model_metrics,
            error_stage="internal",
            error_type=type(error).__name__,
            additional_fields=telemetry_model_fields(
                request_body,
                model_metrics,
            ),
        )

    def compensate_required_logging_failure():
        if response_context_saved:
            try:
                delete_response_context(response_payload["id"], owner_scope)
            except Exception as error:
                app.logger.warning(
                    "chat.response_context_compensation_failed "
                    "request_id=%s error_type=%s",
                    interaction.get("request_id"),
                    type(error).__name__,
                )
        for message_id in (user_message_id, assistant_message_id):
            if message_id:
                try:
                    update_message_status(
                        conversation_id,
                        user_id,
                        message_id,
                        "failed",
                    )
                except Exception as error:
                    app.logger.warning(
                        "chat.message_status_compensation_failed "
                        "request_id=%s error_type=%s",
                        interaction.get("request_id"),
                        type(error).__name__,
                    )

    required_logging_failure_fields = None
    if conversation_id is not None:
        required_logging_failure_fields = {
            "conversation_id": conversation_id,
            "message_stored": bool(user_message_id),
        }

    return terminal_telemetry_json(
        interaction,
        response_payload,
        200,
        "failed" if incomplete else "completed",
        model_metrics=model_metrics,
        error_stage="generation" if incomplete else None,
        error_type="max_output_tokens" if incomplete else None,
        additional_fields=telemetry_model_fields(
            request_body,
            model_metrics,
            response.get("metadata"),
        ),
        required_logging_failure_handler=compensate_required_logging_failure,
        required_logging_failure_fields=required_logging_failure_fields,
    )

def conversation_storage_error(error):
    app.logger.warning("chat.history_unavailable error_type=%s", type(error).__name__)
    return jsonify({"error": "Conversation storage is temporarily unavailable."}), 503


def read_owned_conversation(conversation_id, user_id):
    try:
        conversation = conversations_col.find_one({
            "conversation_id": conversation_id, "user_id": user_id,
        })
        if not conversation:
            return None, None, (jsonify({"error": "Conversation not found"}), 404)
        return conversation, load_conversation_messages(conversation_id, user_id), None
    except Exception as error:
        return None, None, conversation_storage_error(error)


@app.route("/conversations/<conversation_id>/export", methods=["POST"])
def export_conversation(conversation_id):
    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({"error": "Bad request: expected JSON payload"}), 400

    key_doc, failure = request_key()
    if failure is not None:
        return failure
    if not key_doc:
        return jsonify({"error": "Invalid API key"}), 401

    chat_user_context = get_chat_user_context(key_doc)
    if not chat_user_context:
        return jsonify({"error": "Missing chat user context."}), 400

    user_id = chat_user_context["user_id"]

    conversation, messages, failure = read_owned_conversation(conversation_id, user_id)
    if failure is not None:
        return failure

    export_format = str(payload.get("format", "json")).lower().strip()

    if export_format in {"markdown", "md"}:
        markdown_text = format_conversation_markdown(conversation, messages)

        return Response(
            markdown_text,
            mimetype="text/markdown",
            headers={
                "Content-Disposition": f'attachment; filename="rocky-conversation-{conversation_id}.md"'
            }
        )

    if export_format == "json":
        clean_messages = [
            clean_message_for_export(message)
            for message in messages
        ]

        return jsonify({
            "conversation_id": conversation.get("conversation_id"),
            "title": conversation.get("title"),
            "user_id": conversation.get("user_id"),
            "created_at": conversation.get("created_at"),
            "updated_at": conversation.get("updated_at"),
            "message_count": len(clean_messages),
            "messages": clean_messages
        }), 200

    return jsonify({
        "error": "Unsupported export format. Use json or markdown."
    }), 400

HISTORY_PAGE_SIZE = 30


def owned_history_message(owner, reference, *, images=False):
    query = {**owner, "_id": ObjectId(reference)}
    fields = {"conversation_id": 1, "user_id": 1, "created_at": 1}
    if images:
        query["role"] = "user"
        fields["role"] = fields["input_images"] = 1
    options = {"projection": fields} if DB_BACKEND == "mongodb" else {}
    row = messages_col.find_one(query, **options)
    # Mongita's _id shortcut may ignore the other query fields.
    if row and all(row.get(key) == value for key, value in query.items()):
        return row
    return None


def history_page(owner, before=None):
    """Walk the transcript index backwards, with a stable tie-break for equal timestamps."""
    options = {"projection": {"input_images.image_base64": 0}} if DB_BACKEND == "mongodb" else {}
    order = [("created_at", -1), ("_id", -1)]
    rows = []
    if before is not None:
        anchor = owned_history_message(owner, before)
        if not anchor:
            return None
        # Two simple index ranges avoid rescanning newer pages for equal times.
        timestamp = anchor["created_at"]
        tied = {**owner, "created_at": timestamp, "_id": {"$lt": anchor["_id"]}}
        rows.extend(messages_col.find(tied, sort=order, limit=HISTORY_PAGE_SIZE + 1, **options))
        owner = {**owner, "created_at": {"$lt": timestamp}}

    remaining = HISTORY_PAGE_SIZE + 1 - len(rows)
    if remaining:
        rows.extend(messages_col.find(owner, sort=order, limit=remaining, **options))

    page = rows[:HISTORY_PAGE_SIZE]
    messages = []
    for row in reversed(page):
        # No inline image bytes on the browsing path, including for local Mongita.
        images = row.pop("input_images", None)
        message = clean_message_for_export(row)
        if images and row.get("role") == "user":
            message["attachment_id"] = str(row["_id"])
            message["image_count"] = len(images)
        messages.append(message)
    return {"messages": messages, "before": str(page[-1]["_id"]) if len(rows) > len(page) else None}


@app.route("/conversations/<conversation_id>", methods=["POST"])
def get_conversation(conversation_id):
    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({"error": "Bad request: expected JSON payload"}), 400

    key_doc, failure = request_key()
    if failure is not None:
        return failure
    if not key_doc:
        return jsonify({"error": "Invalid API key"}), 401

    chat_user_context = get_chat_user_context(key_doc)
    if not chat_user_context:
        return jsonify({"error": "Missing chat user context."}), 400

    user_id = chat_user_context["user_id"]

    if payload.get("page") is True:
        owner = {"conversation_id": conversation_id, "user_id": user_id}
        before = payload.get("before")
        attachment = payload.get("attachment_id")
        if (before is not None and attachment is not None) or any(
            value is not None and (not isinstance(value, str) or not ObjectId.is_valid(value))
            for value in (before, attachment)
        ):
            return jsonify({"error": "Invalid history reference."}), 400
        try:
            conversation = conversations_col.find_one(owner)
            if not conversation:
                return jsonify({"error": "Conversation not found"}), 404
            if attachment is not None:
                row = owned_history_message(owner, attachment, images=True)
                images = clean_input_images_for_export((row or {}).get("input_images"))
                if not images:
                    return jsonify({"error": "Images not found."}), 404
                return jsonify({"input_images": images})
            page = history_page(owner, before)
            if page is None:
                return jsonify({"error": "History page not found."}), 404
            return jsonify(conversation=clean_conversation_for_list(conversation), **page)
        except Exception as error:
            return conversation_storage_error(error)

    conversation, messages, failure = read_owned_conversation(conversation_id, user_id)
    if failure is not None:
        return failure

    return jsonify({
        "conversation": clean_conversation_for_list(conversation),
        "messages": [
            clean_message_for_export(message)
            for message in messages
        ]
    }), 200

@app.route("/conversations/list", methods=["POST"])
def list_conversations():
    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({"error": "Bad request: expected JSON payload"}), 400

    key_doc, failure = request_key()
    if failure is not None:
        return failure
    if not key_doc:
        return jsonify({"error": "Invalid API key"}), 401

    chat_user_context = get_chat_user_context(key_doc)
    if not chat_user_context:
        return jsonify({"error": "Missing chat user context."}), 400

    user_id = chat_user_context["user_id"]

    try:
        if DB_BACKEND == "mongita":
            conversations = sorted(conversations_col.find({"user_id": user_id}),
                                   key=lambda item: item.get("updated_at", ""), reverse=True)
        else:
            conversations = list(conversations_col.find(
                {"user_id": user_id}, sort=[("updated_at", -1)],
                projection={"conversation_id": 1, "title": 1, "created_at": 1, "updated_at": 1},
            ))
    except Exception as error:
        return conversation_storage_error(error)

    return jsonify({
        "conversations": [
            clean_conversation_for_list(conversation)
            for conversation in conversations
        ]
    }), 200


def loggable_json(value, depth=0):
    """Reject unsupported JSON before redaction and MongoDB's first write.

    Leave room for the enclosing audit document and stored history. Malformed
    bodies follow the existing digest-only logging and rate-limit path.
    """
    if depth > 64:
        return False
    if isinstance(value, dict):
        return all("\x00" not in key and loggable_json(key) and loggable_json(item, depth + 1)
                   for key, item in value.items())
    if isinstance(value, list):
        return all(loggable_json(item, depth + 1) for item in value)
    if isinstance(value, str):
        if not value.isascii():
            value.encode("utf-8")  # Reject unpaired surrogates.
    elif isinstance(value, int):
        return -(2**63) <= value < 2**63
    elif isinstance(value, float):
        return math.isfinite(value)
    return True


def parse_api_request():
    try:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict) and loggable_json(payload):
            return payload
    except (RecursionError, UnicodeEncodeError):
        pass
    return None


def extract_bearer_api_key():
    authorization = request.headers.get("Authorization", "")
    scheme, separator, credentials = authorization.partition(" ")
    if separator != " " or scheme.lower() != "bearer":
        return ""

    return credentials.strip()


def validate_public_request(request_body, validated_images=None):
    def invalid(message, param, code="invalid_value"):
        return {"message": message, "param": param, "code": code}

    supported_fields = {
        "conversation_id",
        "frequency_penalty",
        "input",
        "instructions",
        "max_output_tokens",
        "metadata",
        "model",
        "presence_penalty",
        "previous_response_id",
        "reasoning",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "store",
        "stream",
        "temperature",
        "top_p",
    }
    for field in request_body:
        if field not in supported_fields:
            return invalid(
                f"Parameter '{field}' is not supported.",
                field,
                "unsupported_parameter",
            )

    if "model" not in request_body:
        return invalid("model is required.", "model", "missing_required_parameter")
    model = request_body.get("model")
    if not isinstance(model, str) or model != PUBLIC_MODEL:
        return invalid(
            f"Unsupported model. Use '{PUBLIC_MODEL}'.",
            "model",
            "model_not_found",
        )

    try:
        requested_effort(request_body, INFERENCE_MODEL)
    except ReasoningError as error:
        return invalid(str(error), error.param, error.code)
    try:
        functions = active_tools(request_body, INFERENCE_MODEL)
    except ToolError as error:
        return invalid(str(error), error.param)
    if functions and "conversation_id" in request_body:
        return invalid("Functions are not supported in website conversations.", "conversation_id")

    input_value = request_body.get("input")
    if isinstance(input_value, str):
        if not input_value.strip():
            return invalid("input must not be empty.", "input")
        input_character_count = len(input_value)
    elif isinstance(input_value, list):
        if not input_value:
            return invalid("input must not be empty.", "input")
        input_character_count = 0
        user_message_present = False
        for message_index, message in enumerate(input_value):
            message_param = f"input[{message_index}]"
            if not isinstance(message, dict):
                return invalid("Each input item must be an object.", message_param)
            if is_tool_item(message):
                try:
                    validate_item(message, message_param)
                except ToolError as error:
                    return invalid(str(error), error.param)
                input_character_count += message_character_count(message)
                continue
            role = message.get("role", "user")
            if role not in ("user", "assistant", "system", "developer"):
                return invalid(
                    "Unsupported input role. Expected user, assistant, system or developer.",
                    f"{message_param}.role",
                    "unsupported_role",
                )
            user_message_present = user_message_present or role == "user"
            content = message.get("content")
            if isinstance(content, str):
                if not content.strip():
                    return invalid("Message content must not be empty.", f"{message_param}.content")
                input_character_count += message_character_count(message)
                continue
            if not isinstance(content, list) or not content:
                return invalid(
                    "Message content must be a non-empty string or text-block array.",
                    f"{message_param}.content",
                )
            for block_index, block in enumerate(content):
                block_param = f"{message_param}.content[{block_index}]"
                if not isinstance(block, dict):
                    return invalid("Each content block must be an object.", block_param)
                block_type = block.get("type")
                if not isinstance(block_type, str):
                    return invalid("Content type must be a string.", f"{block_param}.type", "invalid_type")
                if block_type == "input_image":
                    if not ENABLE_IMAGE_INPUT:
                        return invalid(
                            "Content type 'input_image' is not supported.",
                            f"{block_param}.type",
                            "unsupported_content_type",
                        )
                    continue
                if block_type not in TEXT_BLOCK_TYPES:
                    return invalid(
                        f"Content type '{block_type}' is not supported.",
                        f"{block_param}.type",
                        "unsupported_content_type",
                    )
                text = block.get("text")
                if not isinstance(text, str) or not text.strip():
                    return invalid("Text content must not be empty.", f"{block_param}.text")
            input_character_count += message_character_count(message)
        if not user_message_present and not (request_body.get("previous_response_id") and any(map(is_tool_item, input_value))):
            return invalid("input must contain at least one user message.", "input")
    else:
        return invalid(
            "input must be a non-empty string or message array.",
            "input",
            "invalid_type",
        )

    images = []
    if ENABLE_IMAGE_INPUT:
        try:
            images = validate_image_inputs(input_value, IMAGE_INPUT_LIMITS)
        except ImageInputValidationError as error:
            return invalid(error.message, error.param, error.code)
        if isinstance(validated_images, list):
            validated_images.extend(images)
    if images and functions:
        return invalid("Functions with images are not supported.", "tools")

    instructions = request_body.get("instructions")
    if instructions is not None and (
        not isinstance(instructions, str) or not instructions.strip()
    ):
        return invalid("instructions must be a non-empty string.", "instructions")
    input_character_count += len(instructions) if isinstance(instructions, str) else 0
    if functions:
        input_character_count += len(compact(functions))
    if input_character_count > MAX_CONTEXT_CHARS:
        return invalid(
            f"Current input exceeds the {MAX_CONTEXT_CHARS}-character context limit.",
            "input",
            "input_too_large",
        )

    for field in ("store", "stream"):
        if field in request_body and not isinstance(request_body[field], bool):
            return invalid(f"{field} must be a boolean.", field, "invalid_type")
    if request_body.get("stream") is True and not ENABLE_STREAMING:
        return invalid(
            "Streaming is not currently supported.",
            "stream",
            "unsupported_parameter",
        )

    for field in ("conversation_id", "previous_response_id"):
        value = request_body.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return invalid(f"{field} must be a non-empty string.", field, "invalid_type")
    if request_body.get("conversation_id") and request_body.get("previous_response_id"):
        return invalid(
            "conversation_id and previous_response_id cannot be used together.",
            "previous_response_id",
            "invalid_parameter_combination",
        )
    if request_body.get("conversation_id") and request_body.get("store") is False:
        return invalid(
            "conversation_id requires store to be true.",
            "store",
            "invalid_parameter_combination",
        )

    numeric_ranges = {
        "temperature": (0, 2),
        "top_p": (0, 1),
        "frequency_penalty": (-2, 2),
        "presence_penalty": (-2, 2),
    }
    for field, (minimum, maximum) in numeric_ranges.items():
        if field not in request_body:
            continue
        value = request_body[field]
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return invalid(f"{field} must be a finite number.", field, "invalid_type")
        if not minimum <= value <= maximum:
            return invalid(
                f"{field} must be between {minimum} and {maximum}.",
                field,
            )

    if "max_output_tokens" in request_body:
        value = request_body["max_output_tokens"]
        if not isinstance(value, int) or isinstance(value, bool):
            return invalid(
                "max_output_tokens must be an integer.",
                "max_output_tokens",
                "invalid_type",
            )
        output_token_limit = (
            MAX_IMAGE_OUTPUT_TOKENS
            if images or (ENABLE_IMAGE_INPUT and (
                request_body.get("previous_response_id") or request_body.get("conversation_id")
            )) else MAX_OUTPUT_TOKENS
        )
        if not 1 <= value <= output_token_limit:
            return invalid(
                "max_output_tokens must be between 1 and "
                f"{output_token_limit}.",
                "max_output_tokens",
            )

    metadata = request_body.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict):
            return invalid("metadata must be an object.", "metadata", "invalid_type")
        if len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) > 16 * 1024:
            return invalid("metadata must not exceed 16 KiB.", "metadata", "metadata_too_large")

    return None


def check_key(key):
    return get_key_doc(key) is not None

def utc_now():
    return datetime.now(timezone.utc).isoformat()

def hash_api_key(key):
    return hash_api_key_value(key)


def authorized_key_doc(key_doc):
    """Validate current policy and return the request-local owner identity."""
    if not isinstance(key_doc, dict):
        return None
    # Optional collections in the shared policy helper must not make account
    # or course checks optional when authenticating an API request.
    course_key = "course_id" in key_doc
    needs_user = key_doc.get("key_scope") == "user-default" or (
        course_key and normalize_identity(key_doc.get("owner_type")) != "group"
    )
    courses = current_policy_collection("courses", courses_col) if course_key else None
    users = current_policy_collection("users", users_col) if needs_user else None
    if (course_key and courses is None) or (needs_user and users is None):
        raise RuntimeError("Key policy storage is unavailable.")
    accounts = None
    if course_key and needs_user:
        # Keep authorization tied to the original enrollment. Use the registered
        # account for queue fairness even before an email handout is linked.
        owner = normalize_identity(key_doc.get("owner_id"))
        account = users.find_one({"id": owner}) or users.find_one({"email": owner})
        accounts = {owner: account}
        key_doc = dict(key_doc, _account_id=normalize_identity((account or {}).get("id")))
    return key_doc if key_is_active(key_doc, courses, users, accounts=accounts) else None


def current_policy_collection(name, collection):
    # Like key reads, local Mongita policy reads must see other processes' writes.
    if MONGITA_KEY_READ_REFRESH_ENABLED:
        return MongitaClientDisk(str(MONGITA_PATH))[DB_NAME][name]
    return collection


def is_service_key_doc(key_doc):
    if not isinstance(key_doc, dict):
        return False
    return (
        str(key_doc.get("owner_type") or "").strip().lower() == "service"
        or str(key_doc.get("key_scope") or "").strip().lower() == "service"
    )


def is_trusted_web_key_doc(key_doc):
    if not isinstance(key_doc, dict):
        return False
    return (
        is_service_key_doc(key_doc)
        or str(key_doc.get("key_scope") or "").strip().lower()
        == "user-default"
    )


def normalize_identity(value):
    return str(value).strip().lower() if value is not None else ""


def has_valid_internal_proxy_secret():
    if not INTERNAL_PROXY_SECRET:
        return False
    provided = request.headers.get("X-Rocky-Internal-Secret", "")
    return bool(provided) and hmac.compare_digest(
        provided.encode("utf-8"), INTERNAL_PROXY_SECRET.encode("utf-8")
    )


def forwarded_identity_headers_present():
    return any(
        request.headers.get(name)
        for name in (
            "X-Rocky-User-Id",
            "X-Rocky-User-Email",
            "X-Rocky-User-Name",
            "X-Rocky-User-Is-Admin",
        )
    )


def get_forwarded_user_context():
    if not has_valid_internal_proxy_secret():
        return {
            "user_id": None,
            "user_email": None,
            "user_name": None,
        }
    user_id = normalize_identity(request.headers.get("X-Rocky-User-Id"))
    user_email = normalize_identity(request.headers.get("X-Rocky-User-Email"))
    user_name = str(request.headers.get("X-Rocky-User-Name") or "").strip()

    return {
        "user_id": user_id or user_email,
        "user_email": user_email or None,
        "user_name": user_name or None,
    }


def get_chat_user_context(key_doc):
    if (
        is_trusted_web_key_doc(key_doc)
        and forwarded_identity_headers_present()
        and not has_valid_internal_proxy_secret()
    ):
        return None
    if is_service_key_doc(key_doc):
        context = get_forwarded_user_context()
        if not context["user_id"]:
            return None
        return context

    if is_trusted_web_key_doc(key_doc) and has_valid_internal_proxy_secret():
        context = get_forwarded_user_context()
        if context["user_id"]:
            return context

    user_id = get_owner_id(key_doc)
    if not user_id:
        return None

    user_email = normalize_identity(key_doc.get("email")) if isinstance(key_doc, dict) else ""

    return {
        "user_id": user_id,
        "user_email": user_email or None,
        "user_name": None,
    }


def is_trusted_web_request(key_doc):
    return (
        is_trusted_web_key_doc(key_doc)
        and has_valid_internal_proxy_secret()
        and bool(get_forwarded_user_context().get("user_id"))
    )


def find_valid_key_doc(collection, query):
    if collection is None:
        raise RuntimeError("Key storage is unavailable.")
    return authorized_key_doc(collection.find_one(query))


def current_api_keys_collection():
    """Return a fresh Mongita key view so cross-process writes are visible."""
    if not MONGITA_KEY_READ_REFRESH_ENABLED:
        return api_keys_col

    return MongitaClientDisk(str(MONGITA_PATH))[DB_NAME]["api_keys"]


def development_auth_bypass_enabled():
    bypass_requested = os.getenv("ROCKY_DEV_AUTH_BYPASS", "false").strip().lower() == "true"
    if not bypass_requested:
        return False
    if APP_ENV != "development":
        logging.warning(
            "Ignoring ROCKY_DEV_AUTH_BYPASS outside development. app_env=%s",
            APP_ENV,
        )
        return False
    return True

def get_key_doc(key):
    """
    Returns the API key document if valid.

    Development bypass:
    Set ROCKY_DEV_AUTH_BYPASS=true to skip real API key validation locally.
    This is only for local/dev history testing.
    """
    if development_auth_bypass_enabled():
        return {
            "api-key": "dev-bypass",
            "key_id": DEVELOPMENT_BYPASS_KEY_ID,
            "owner_id": "dev-user",
        }

    normalized_key = key.strip() if isinstance(key, str) else ""
    if not normalized_key:
        return None

    key_hash = hash_api_key(normalized_key)

    return find_valid_key_doc(current_api_keys_collection(), {"hash": key_hash})

def get_owner_id(key_doc):
    """Gets the user ID to see who owns the conversation"""
    if not key_doc:
        return "unknown-user"

    return str(
        key_doc.get("user_id")
        or key_doc.get("owner_id")
        or key_doc.get("email")
        or key_doc.get("_id")
        or "unknown-user"
    )


def queue_owner_tag(key_doc):
    """Fairness follows the authenticated owner, not a key slot or conversation."""
    owner_id = normalize_identity(key_doc.get("owner_id"))
    if is_trusted_web_request(key_doc):
        scope = ["person", get_forwarded_user_context()["user_id"]]
    elif normalize_identity(key_doc.get("owner_type")) == "group":
        scope = ["group", key_doc.get("course_id"), owner_id]
    elif owner_id:
        scope = ["person", key_doc.get("_account_id") or owner_id]
    else:
        scope = ["key", key_doc.get("key_id")]
    # The bridge only needs equality. Never send a student ID, email or API key.
    return hmac.new(
        GRANITE_AUTH_TOKEN.encode(), b"queue:" + json.dumps(scope).encode(), "sha256"
    ).hexdigest()


def response_owner_scope(key_doc):
    if is_trusted_web_request(key_doc):
        context = get_forwarded_user_context()
        return f"web-user:{context['user_id']}"
    credential_id = (
        key_doc.get("credential_id")
        or key_doc.get("key_id")
        or key_doc.get("hash")
        or get_owner_id(key_doc)
    )
    return f"credential:{credential_id}"


CONTEXT_ERROR_MESSAGE = "Response storage is temporarily unavailable."
CONTEXT_ERROR_CODE = "response_storage_unavailable"


def context_unavailable(interaction, error, *, model_metrics=None, request_body=None, generated_text=None):
    app.logger.warning(
        "chat.context_unavailable request_id=%s error_type=%s",
        interaction.get("request_id"), type(error).__name__,
    )
    return terminal_telemetry_json(
        interaction, api_error(CONTEXT_ERROR_MESSAGE, error_type="server_error", code=CONTEXT_ERROR_CODE),
        503, "failed", error_stage="conversation", error_type=CONTEXT_ERROR_CODE,
        model_metrics=model_metrics, generated_text=generated_text,
        additional_fields=telemetry_model_fields(request_body, model_metrics) if request_body else None,
    )


def store_completed_response(payload, owner_scope, history, current_messages):
    """Save the same continuation for buffered and streamed output."""
    messages = [*history, *current_messages]
    text = payload["output_text"]
    if text.strip():
        messages.append({"role": "assistant", "content": [{"type": "output_text", "text": text}]})
    messages.extend(item for item in payload["output"] if is_tool_item(item))
    save_response_context(payload["id"], owner_scope, messages)


def load_response_context(response_id, owner_scope):
    if responses_col is None:
        raise RuntimeError("Response storage is unavailable.")
    response_doc = responses_col.find_one({
        "response_id": response_id,
        "owner_scope": owner_scope,
    })
    if response_doc is None:
        return None
    context_messages = response_doc.get("context_messages")
    if not isinstance(context_messages, list) or not all(isinstance(m, dict) for m in context_messages):
        raise ValueError("Invalid stored response context.")
    return context_messages


def save_response_context(response_id, owner_scope, context_messages):
    if responses_col is None:
        raise RuntimeError("Response storage is unavailable.")
    responses_col.insert_one({
        "response_id": response_id,
        "owner_scope": owner_scope,
        "model": PUBLIC_MODEL,
        "context_messages": context_messages,
        "created_at": utc_now(),
    })


def delete_response_context(response_id, owner_scope):
    """Remove a context that must not remain usable after failed finalization."""
    if responses_col is None:
        return False
    result = responses_col.delete_one({
        "response_id": response_id,
        "owner_scope": owner_scope,
    })
    return getattr(result, "deleted_count", 0) == 1


def message_character_count(message):
    if not isinstance(message, dict):
        return 0
    return len(compact(message)) if is_tool_item(message) else len(extract_message_content_text(message.get("content")))


def message_image_usage(message):
    """Return trusted normalized image count, decoded bytes, and pixels."""
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return 0, 0, 0
    count = 0
    total_bytes = 0
    total_pixels = 0
    for block in message["content"]:
        if not isinstance(block, dict) or block.get("type") != "input_image":
            continue
        byte_length = block.get("byte_length")
        width = block.get("width")
        height = block.get("height")
        if (not all(isinstance(n, int) and not isinstance(n, bool) and n > 0
                    for n in (byte_length, width, height))
                or byte_length > MAX_IMAGE_BYTES or width * height > MAX_IMAGE_PIXELS):
            # Old images may predate a lower per-image cap. Exclude this turn.
            return MAX_IMAGES_PER_REQUEST + 1, 0, 0
        count += 1
        total_bytes += byte_length
        total_pixels += width * height
    return count, total_bytes, total_pixels


def without_image_blocks(messages):
    """Return history with image blocks removed for a safe feature rollback."""
    sanitized = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            sanitized.append(message)
            continue
        retained_content = [
            block
            for block in content
            if not isinstance(block, dict) or block.get("type") != "input_image"
        ]
        if not retained_content:
            continue
        sanitized.append({**message, "content": retained_content})
    return sanitized


def messages_contain_images(messages):
    """Return whether normalized model input contains an image block."""
    return any(
        isinstance(block, dict) and block.get("type") == "input_image"
        for message in messages if isinstance(message, dict)
        for block in (
            message.get("content")
            if isinstance(message.get("content"), list)
            else []
        )
    )


def output_token_ceiling(messages):
    return MAX_IMAGE_OUTPUT_TOKENS if messages_contain_images(messages) else MAX_OUTPUT_TOKENS


class ContextLimitExceeded(Exception):
    """A continuation needs a prior exchange that cannot fit in the budget."""


def bounded_history_messages(history_messages, current_messages, instructions=None, reserved_chars=0):
    history = history_messages if isinstance(history_messages, list) else []
    original_history_count = len(history)
    current_size = sum(message_character_count(message) for message in current_messages)
    if isinstance(instructions, str):
        current_size += len(instructions)
    remaining = max(0, MAX_CONTEXT_CHARS - current_size - reserved_chars)
    current_image_count = 0
    current_image_bytes = 0
    current_image_pixels = 0
    for message in current_messages:
        count, byte_count, pixel_count = message_image_usage(message)
        current_image_count += count
        current_image_bytes += byte_count
        current_image_pixels += pixel_count
    remaining_images = max(0, MAX_IMAGES_PER_REQUEST - current_image_count)
    remaining_image_bytes = max(
        0,
        MAX_IMAGE_TOTAL_BYTES - current_image_bytes,
    )
    remaining_image_pixels = max(
        0,
        MAX_IMAGE_TOTAL_PIXELS - current_image_pixels,
    )

    # Walk backwards one user-led turn at a time. Assistant text, calls and
    # results must never outlive the prompt that produced them.
    selected_reversed = []
    end = len(history)
    for start in range(len(history) - 1, -1, -1):
        if start and history[start].get("role") != "user":
            continue
        turn = history[start:end]
        end = start
        if not ENABLE_IMAGE_INPUT:
            stripped = without_image_blocks(turn)
            if len(stripped) != len(turn):
                continue  # An image-only prompt disappeared. Drop its answer too.
            turn = stripped
        if turn[0].get("role") == "assistant" or is_tool_item(turn[0]):
            continue
        for message in turn:
            remaining -= message_character_count(message)
            count, byte_count, pixel_count = message_image_usage(message)
            remaining_images -= count
            remaining_image_bytes -= byte_count
            remaining_image_pixels -= pixel_count
        if min(remaining, remaining_images, remaining_image_bytes, remaining_image_pixels) < 0:
            break
        selected_reversed.extend(reversed(turn))

    selected_reversed.reverse()
    return selected_reversed, original_history_count - len(selected_reversed)


def should_store_response(request_body):
    """Responses are stored by default; institutional telemetry is independent."""
    return not (
        isinstance(request_body, dict)
        and request_body.get("store") is False
    )


def should_use_web_history(request_body, key_doc):
    if not isinstance(request_body, dict) or not should_store_response(request_body):
        return False
    return bool(request_body.get("conversation_id")) or is_trusted_web_request(key_doc)


def extract_user_message_text(request_body):
    """Extracts the latest user message from the request body."""
    if isinstance(request_body, str):
        return request_body if request_body.strip() else ""

    if not isinstance(request_body, dict):
        return ""

    input_value = request_body.get("input")
    if isinstance(input_value, str):
        return input_value if input_value.strip() else ""

    if not isinstance(input_value, list):
        return ""

    for message in reversed(input_value):
        if not isinstance(message, dict) or message.get("role", "user") != "user":
            continue
        # Image-only prompts have no text. Do not borrow a previous prompt.
        return extract_message_content_text(message.get("content"))
    return ""


class ConversationBusy(Exception):
    """Another worker owns this website conversation."""


# Longer than the normal queue + generation window. A crashed worker must
# not leave a conversation locked permanently.
TURN_LEASE_SECONDS = GRANITE_TIMEOUT_SECONDS + 60


def renew_web_turn(interaction):
    turn = interaction.get("web_turn")
    if not turn:
        return
    expires = time.time() + TURN_LEASE_SECONDS
    result = conversations_col.update_one(turn, {"$set": {"turn_expires": expires}})
    if not result.matched_count:
        raise ConversationBusy()
    interaction["renew_turn_at"] = expires - TURN_LEASE_SECONDS / 2


def release_web_turn(interaction):
    turn = interaction.pop("web_turn", None)
    if not turn:
        return
    try:
        # A delayed close must never release a newer worker's claim.
        conversations_col.update_one(turn, {"$set": {"active_turn": None, "turn_expires": None}})
    except Exception as error:
        app.logger.warning("chat.turn_release_failed request_id=%s error_type=%s",
                           interaction["request_id"], type(error).__name__)


def get_or_create_conversation(user_id, conversation_id, first_message, user_context=None, *, interaction):
    """Claim before reading history. A new chat is born with its first turn claimed."""
    owner = {"conversation_id": conversation_id or str(uuid4()), "user_id": user_id}
    claim = {"active_turn": interaction["request_id"], "turn_expires": time.time() + TURN_LEASE_SECONDS}

    if conversation_id:
        existing = conversations_col.find_one(owner)
        if not existing:
            return None
        if existing.get("active_turn") and (existing.get("turn_expires") or 0) > time.time():
            raise ConversationBusy()
        # Including expiry prevents taking over a turn renewed since the read.
        expected = {**owner, "active_turn": {"$eq": existing.get("active_turn")},
                    "turn_expires": {"$eq": existing.get("turn_expires")}}
        if not conversations_col.update_one(expected, {"$set": claim}).matched_count:
            raise ConversationBusy()
    else:
        context = user_context or {}
        conversations_col.insert_one({
            **owner, **claim,
            "user_email": context.get("user_email"),
            "user_name": context.get("user_name"),
            "title": first_message[:60].strip() or "New Chat",
            "created_at": utc_now(),
            "updated_at": utc_now(),
        })

    interaction["web_turn"] = {**owner, "active_turn": claim["active_turn"]}
    interaction["renew_turn_at"] = claim["turn_expires"] - TURN_LEASE_SECONDS / 2
    return owner["conversation_id"]


def save_message(
    conversation_id,
    user_id,
    role,
    content,
    model=None,
    user_context=None,
    status="sent",
    input_images=None,
    turn_id=None,
):
    """
    Saves one chat message to MongoDB/Mongita.

    Each user or assistant turn becomes one document in the messages collection.
    """
    context = user_context if isinstance(user_context, dict) else {}

    message_id = str(uuid4())
    message_document = {
        "message_id": message_id,
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "user_id": user_id,
        "user_email": context.get("user_email"),
        "role": role,
        "content": content,
        "model": model,
        "status": status,
        "created_at": utc_now()
    }
    if isinstance(input_images, list) and input_images:
        message_document["input_images"] = input_images
    messages_col.insert_one(message_document)

    # The message is durable. A failed sidebar refresh must not trigger another
    # insert or stop the caller from updating this message's delivery status.
    try:
        conversations_col.update_one(
            {"conversation_id": conversation_id, "user_id": user_id},
            {"$set": {"updated_at": message_document["created_at"]}},
        )
    except Exception as error:
        app.logger.warning("chat.timestamp_update_failed message_id=%s error_type=%s",
                           message_id, type(error).__name__)

    return message_id


def update_message_status(conversation_id, user_id, message_id, status):
    """Updates the durable delivery state for one owned chat message."""
    messages_col.update_one(
        {
            "conversation_id": conversation_id,
            "user_id": user_id,
            "message_id": message_id,
        },
        {"$set": {"status": status}},
    )

def load_recent_messages(conversation_id, user_id, limit=20):
    """Read only the newest eligible rows, in stable chronological order."""
    if limit <= 0:
        return []
    # MongoDB can exclude nested fields. Budget using image metadata before
    # downloading potentially many megabytes of discarded image payloads.
    options = {"projection": {"input_images.image_base64": 0}} if DB_BACKEND == "mongodb" else {}
    newest = list(messages_col.find(
        {"conversation_id": conversation_id, "user_id": user_id,
         "status": {"$in": ["sent", None]}},  # Older messages may predate status.
        sort=[("created_at", -1), ("_id", -1)], limit=limit, **options,
    ))
    if DB_BACKEND == "mongodb":
        for row in newest:
            for image in row.get("input_images") or []:
                image["_source_id"] = row["_id"]
    newest.reverse()
    return newest


def load_retained_images(history, conversation_id, user_id):
    """Restore only retained website images, never current input or API history."""
    pending = {}
    for message in history:
        for block in message["content"]:
            if block.get("type") == "input_image":
                pending.setdefault(block.pop("_source_id"), []).append(block)
    if not pending:
        return
    rows = messages_col.find(
        {"_id": {"$in": list(pending)}, "conversation_id": conversation_id, "user_id": user_id,
         "role": "user", "status": {"$in": ["sent", None]}},
        projection={"input_images": 1},
    )
    for row in rows:
        expected = pending.pop(row["_id"])
        images = row["input_images"]
        if len(images) != len(expected):
            raise ValueError("Stored image count changed.")
        for block, image in zip(expected, images):
            encoded = image.pop("image_base64")
            if block != image:
                raise ValueError("Stored image metadata changed.")
            block["image_base64"] = encoded
    if pending:
        raise ValueError("Stored images unavailable.")


def load_conversation_messages(conversation_id, user_id):
    """
    Loads every message for one conversation owned by this user.
    Used for export, not model context.
    """
    return list(messages_col.find(
        {"conversation_id": conversation_id, "user_id": user_id},
        sort=[("created_at", 1), ("_id", 1)],
    ))

def clean_conversation_for_list(conversation):
    return {
        "conversation_id": conversation.get("conversation_id"),
        "title": conversation.get("title"),
        "created_at": conversation.get("created_at"),
        "updated_at": conversation.get("updated_at")
    }


def clean_message_for_export(message):
    """
    Removes Mongo/internal fields so jsonify does not choke on ObjectId.
    """
    exported = {
        "message_id": message.get("message_id"),
        "role": message.get("role"),
        "content": message.get("content"),
        "model": message.get("model"),
        "status": message.get("status", "sent"),
        "created_at": message.get("created_at")
    }
    input_images = clean_input_images_for_export(message.get("input_images"))
    if input_images:
        exported["input_images"] = input_images
    return exported


def clean_input_images_for_export(value):
    """Convert private normalized images back to safe public content blocks."""
    exported = []
    for block in value if isinstance(value, list) else []:
        if not isinstance(block, dict) or block.get("type") != "input_image":
            continue
        mime_type = block.get("mime_type")
        encoded = block.get("image_base64")
        byte_length = block.get("byte_length")
        if (
            mime_type not in {"image/jpeg", "image/png", "image/webp"}
            or not isinstance(encoded, str)
            or not encoded
            or not isinstance(byte_length, int)
            or isinstance(byte_length, bool)
            or byte_length < 1
        ):
            continue
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            continue
        if len(decoded) != byte_length:
            continue
        exported.append({
            "type": "input_image",
            "image_url": f"data:{mime_type};base64,{encoded}",
            "detail": "auto",
        })
    return exported


def format_conversation_markdown(conversation, messages):
    """
    Converts one conversation into a readable Markdown transcript.
    """
    title = conversation.get("title", "Rocky Conversation")
    conversation_id = conversation.get("conversation_id", "")
    created_at = conversation.get("created_at", "")
    updated_at = conversation.get("updated_at", "")

    lines = [
        f"# {title}",
        "",
        f"- Conversation ID: `{conversation_id}`",
        f"- Created at: {created_at}",
        f"- Updated at: {updated_at}",
        "",
        "---",
        ""
    ]

    for message in messages:
        role = str(message.get("role", "unknown")).title()
        created = message.get("created_at", "")
        content = str(message.get("content", "")).strip()
        input_images = clean_input_images_for_export(message.get("input_images"))

        lines.extend([
            f"## {role}",
            "",
            f"*{created}*",
            "",
            content,
            *(
                [f"*{len(input_images)} attached image(s)*", ""]
                if input_images
                else []
            ),
            "",
            "---",
            ""
        ])

    return "\n".join(lines)

def messages_to_granite_input(messages):
    """Only replay complete web turns. Exports still include every row."""
    history = []
    prompt = None
    for message in messages:
        if message.get("status", "sent") != "sent":
            prompt = None
            continue
        if message.get("role") == "user":
            prompt = message
            continue
        if (prompt and message.get("role") == "assistant"
                and prompt.get("turn_id") == message.get("turn_id")):
            text = prompt.get("content") or ""
            answer = message.get("content") or ""
            images = prompt.get("input_images") or []
            if (text.strip() or images) and answer.strip():
                blocks = [{"type": "input_text", "text": text}] if text.strip() else []
                history.extend([
                    {"role": "user", "content": [*blocks, *images]},
                    {"role": "assistant", "content": [{"type": "output_text", "text": answer}]},
                ])
        prompt = None
    return history


def extract_message_content_text(content):
    if isinstance(content, str):
        return content if content.strip() else ""
    if not isinstance(content, list):
        return ""

    text_parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") not in TEXT_BLOCK_TYPES:
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            text_parts.append(text)
    return "\n".join(text_parts)


def latest_user_image_blocks(messages):
    """Return normalized images attached to the latest current user message."""
    for message in reversed(messages if isinstance(messages, list) else []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            return []
        return [
            dict(block)
            for block in content
            if isinstance(block, dict) and block.get("type") == "input_image"
        ]
    return []


def normalize_input_messages(input_value, validated_images=None):
    if isinstance(input_value, str):
        if not input_value.strip():
            return []
        return [{
            "role": "user",
            "content": [{"type": "input_text", "text": input_value}],
        }]

    if not isinstance(input_value, list):
        return []

    images_by_message = {}
    for image in validated_images or []:
        images_by_message.setdefault(image.message_index, {})[image.block_index] = image

    normalized_messages = []
    for message_index, message in enumerate(input_value):
        if not isinstance(message, dict):
            continue
        if is_tool_item(message):
            normalized_messages.append(dict(message))
            continue
        role = str(message.get("role") or "user").strip().lower()
        if role not in {"user", "assistant", "system", "developer"}:
            continue
        if role == "developer":
            role = "system"
        content = []
        submitted_content = message.get("content")
        if isinstance(submitted_content, str):
            if submitted_content.strip():
                content.append({
                    "type": "output_text" if role == "assistant" else "input_text",
                    "text": submitted_content,
                })
        elif isinstance(submitted_content, list):
            message_images = images_by_message.get(message_index, {})
            for block_index, block in enumerate(submitted_content):
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type in TEXT_BLOCK_TYPES:
                    text = block.get("text")
                    if isinstance(text, str) and text.strip():
                        content.append({
                            "type": (
                                "output_text" if role == "assistant" else "input_text"
                            ),
                            "text": text,
                        })
                    continue
                image = message_images.get(block_index)
                if block_type == "input_image" and image is not None:
                    content.append(image.internal_block())
        if not content:
            continue
        normalized_messages.append({
            "role": role,
            "content": content,
        })
    return normalized_messages


def build_granite_payload_with_context(
    request_body,
    history_messages=None,
    validated_images=None,
):
    if request_body is None:
        return None, [], 0, []

    if isinstance(request_body, str):
        request_body = {"input": request_body}

    if not isinstance(request_body, dict):
        return None, [], 0, []

    current_messages = normalize_input_messages(
        request_body.get("input"),
        validated_images=validated_images,
    )
    if not current_messages:
        return None, [], 0, []

    instructions = request_body.get("instructions")
    if instructions is not None:
        if not isinstance(instructions, str) or not instructions.strip():
            return None, [], 0, []

    history = history_messages or []
    functions = active_tools(request_body, INFERENCE_MODEL)
    tool_history = any(map(is_tool_item, history)) or any(map(is_tool_item, current_messages))
    if tool_history:
        if not supported_efforts(INFERENCE_MODEL) or request_body.get("conversation_id"):
            raise ToolError("input", "Function history requires Qwen API requests.")
        if request_body.get("previous_response_id") and any(m.get("type") == "function_call" for m in current_messages):
            raise ToolError("input", "Do not introduce replayed calls when continuing a stored response.")
        validate_sequence([*history, *current_messages])
    retained_history, omitted_history_count = bounded_history_messages(
        history_messages,
        current_messages,
        instructions=instructions,
        reserved_chars=len(compact(functions)) if functions else 0,
    )
    input_messages = [*retained_history, *current_messages]
    if tool_history:
        # The full sequence was validated above. A result at the start must
        # resolve calls from the newest user turn, never a client-supplied ID
        # from an older turn. Trimming either keeps that turn or drops it all.
        if not retained_history and current_messages[0].get("type") == "function_call_output":
            raise ContextLimitExceeded()
        validate_sequence(input_messages)
    if (tool_history or functions) and messages_contain_images(input_messages):
        raise ToolError("tools", "Functions with image history are not supported.")
    if isinstance(instructions, str):
        input_messages.insert(0, {
            "role": "system",
            "content": [{"type": "input_text", "text": instructions.strip()}],
        })

    payload = {
        "model": INFERENCE_MODEL,
        "input": input_messages,
        "max_output_tokens": request_body.get(
            "max_output_tokens", output_token_ceiling(input_messages)
        ),
    }

    if functions:
        payload["tools"] = functions
    for option in (
        "frequency_penalty",
        "presence_penalty",
        "reasoning",
        "tool_choice",
        "parallel_tool_calls",
        "temperature",
        "top_p",
    ):
        if option in request_body:
            payload[option] = request_body[option]

    return payload, current_messages, omitted_history_count, retained_history


def _build_granite_payload(request_body):
    payload, _current_messages, _omitted_history_count, _retained_history = (
        build_granite_payload_with_context(request_body)
    )
    return payload


def public_reasoning(request_body):
    if supported_efforts(INFERENCE_MODEL):
        return {"effort": request_body.get("reasoning", {}).get("effort", DEFAULT_REASONING_EFFORT)}
    return None


def bridge_reasoning_matches(request_body, metadata):
    """An older or differently configured bridge must not confirm an unapplied effort."""
    expected = public_reasoning(request_body)
    return expected is None or (
        isinstance(metadata, dict)
        and metadata.get("effective_effort") == expected["effort"]
        and "requested_effort" in metadata
        and metadata["requested_effort"] == request_body.get("reasoning", {}).get("effort")
        and isinstance(metadata.get("thinking_present"), bool)
    )


def append_response_calls(payload, calls):
    if calls and not payload["output_text"].strip():
        payload["output"] = []
        payload["output_text"] = ""
    for call in calls:
        fn = call["function"]
        payload["output"].append({
            "type": "function_call", "status": "completed",
            "id": f"fc_{uuid4().hex}", "call_id": f"call_{uuid4().hex}",
            "name": fn["name"], "arguments": compact(fn["arguments"]),
        })


def build_response_payload(
    output_text,
    request_body,
    model_metrics,
    *,
    response_id=None,
    message_id=None,
    created_at=None,
):
    response_id = response_id or f"resp_{uuid4().hex}"
    message_id = message_id or f"msg_{uuid4().hex}"
    prompt_tokens = int((model_metrics or {}).get("prompt_eval_count") or 0)
    output_tokens = int((model_metrics or {}).get("eval_count") or 0)
    incomplete = (model_metrics or {}).get("stop_reason") == "length"
    status = "incomplete" if incomplete else "completed"

    payload = {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()) if created_at is None else created_at,
        "status": status,
        "model": PUBLIC_MODEL,
        **response_tool_settings(request_body or {}),
        "output": [{
            "id": message_id,
            "type": "message",
            "status": status,
            "role": "assistant",
            "content": [{
                "type": "output_text",
                "text": output_text,
                "annotations": [],
            }],
        }],
        "output_text": output_text,
        "metadata": (
            request_body.get("metadata", {})
            if isinstance(request_body, dict)
            and isinstance(request_body.get("metadata", {}), dict)
            else {}
        ),
        "usage": {
            "input_tokens": prompt_tokens,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": prompt_tokens + output_tokens,
        },
    }

    if incomplete:
        payload["incomplete_details"] = {"reason": "max_output_tokens"}

    if isinstance(request_body, dict):
        if (reasoning := public_reasoning(request_body)) is not None:
            payload["reasoning"] = reasoning
        for field in ("max_output_tokens", "temperature", "top_p"):
            if field in request_body:
                payload[field] = request_body[field]
    return payload


def extract_granite_telemetry(data):
    if not isinstance(data, dict):
        return {}
    telemetry = data.get("telemetry")
    if not isinstance(telemetry, dict):
        return {}
    provider = telemetry.get("provider")
    metrics = dict(provider) if isinstance(provider, dict) else {}
    metrics["model_input_bytes"] = telemetry.get("model_input_bytes")
    metrics["model_output_bytes"] = telemetry.get("model_output_bytes")
    metrics["queue"] = telemetry.get("queue")
    return sanitize_model_metrics(metrics)


def model_failure(error_type, metrics=None, message=None):
    messages = {
        "bad_request": "Granite rejected the request.",
        "busy": "The model is busy. Try again shortly.",
        "timeout": "Model request timed out.",
        "bad_response": "Granite returned an invalid response.",
    }
    return {
        "error": (
            message.strip()[:512]
            if isinstance(message, str) and message.strip()
            else messages.get(error_type, "Model service request failed.")
        ),
        "error_type": error_type,
        "_telemetry": metrics or {},
    }


def completed_tool_calls(reply, tools, parallel, stop_reason):
    # An older bridge may silently ignore definitions; require its acknowledgement.
    raw = reply.get("tool_calls") if tools else reply.get("tool_calls", [])
    if not isinstance(raw, list):
        raise ToolError("tool_calls", "Expected a list of calls.")
    if stop_reason == "length":
        return []  # Truncated proposals are never actionable.
    if raw and stop_reason != "stop":
        raise ToolError("tool_calls", "Unfinished calls.")
    return validated_calls(raw, tools, parallel)


def generation_headers(owner_tag):
    headers = {}
    if GRANITE_AUTH_TOKEN:
        headers["X-Rocky-Granite-Token"] = GRANITE_AUTH_TOKEN
    if owner_tag:
        headers["X-Rocky-Queue-Owner"] = owner_tag
    return headers


def request_ai(request_body, *, normalized=False, owner_tag=None):
    payload = request_body if normalized else _build_granite_payload(request_body)
    if payload is None:
        return model_failure("bad_request")

    try:
        resp = requests.post(
            GRANITE_URL,
            json=payload,
            headers=generation_headers(owner_tag),
            timeout=GRANITE_TIMEOUT_SECONDS,
        )
    except requests.Timeout:
        return model_failure("timeout")
    except requests.RequestException:
        return model_failure("network")

    response_status = getattr(resp, "status_code", 500)
    try:
        data = resp.json()
    except ValueError:
        if response_status == 504:
            return model_failure("timeout")
        error_type = "bad_response" if 200 <= response_status < 300 else "network"
        return model_failure(error_type)

    if not isinstance(data, dict):
        if response_status == 504:
            return model_failure("timeout")
        return model_failure(
            "bad_response" if 200 <= response_status < 300 else "network"
        )

    model_metrics = extract_granite_telemetry(data)
    granite_error = data.get("error")
    granite_error_type = (
        granite_error.get("type")
        if isinstance(granite_error, dict)
        else None
    )

    if not 200 <= response_status < 300 or granite_error is not None:
        error_type = granite_http_error_kind(
            response_status,
            granite_error_type,
        )
        safe_message = None
        if error_type == "bad_request" and isinstance(granite_error, dict):
            safe_message = granite_error.get("message")
        return model_failure(error_type, model_metrics, message=safe_message)

    output_text = data.get("output_text")
    if not bridge_reasoning_matches(payload, data.get("metadata")):
        return model_failure("bad_response", model_metrics)
    try:
        tools = active_tools(payload, INFERENCE_MODEL)
        calls = completed_tool_calls(data, tools, payload.get("parallel_tool_calls", True), model_metrics.get("stop_reason"))
    except ToolError:
        return model_failure("bad_response", model_metrics)
    if not isinstance(output_text, str) or (
        not output_text.strip() and not calls and model_metrics.get("stop_reason") != "length"
    ):
        return model_failure("bad_response", model_metrics)

    result = dict(data)
    if calls or "tool_calls" in result:
        result["tool_calls"] = calls
    result.pop("telemetry", None)
    result["_telemetry"] = model_metrics
    return result


def request_ai_stream(request_body, *, normalized=False, owner_tag=None):
    payload = request_body if normalized else _build_granite_payload(request_body)
    if payload is None:
        return model_failure("bad_request")

    try:
        return open_granite_stream(
            GRANITE_URL,
            payload,
            generation_headers(owner_tag),
            GRANITE_TIMEOUT_SECONDS,
            INFERENCE_MODEL,
        )
    except GraniteStreamError as error:
        model_metrics = extract_granite_telemetry({
            "telemetry": error.telemetry,
        })
        return model_failure(
            error.kind,
            model_metrics,
            message=error.message if error.kind == "bad_request" else None,
        )


class PublicStreamFinalizationError(Exception):
    def __init__(self, message, code, error_type="model_error", stage="internal"):
        self.stage = stage
        super().__init__(message)
        self.message = message
        self.code = code
        self.error_type = error_type


def stream_failure_details(error_type):
    details = {
        "timeout": (
            "Model request timed out.",
            "model_timeout",
            "ollama",
            "timed_out",
        ),
        "network": (
            "Model service request failed.",
            "model_service_unavailable",
            "granite",
            "failed",
        ),
        "bad_response": (
            "Granite returned an invalid response.",
            "invalid_model_response",
            "granite",
            "failed",
        ),
        "cancelled": (
            "Model generation was cancelled.",
            "response_cancelled",
            "granite",
            "failed",
        ),
        "busy": (
            "The model is busy. Try again shortly.",
            "model_busy",
            "granite",
            "failed",
        ),
    }
    return details.get(error_type, (
        "Model service request failed.",
        "model_error",
        "granite",
        "failed",
    ))


class PublicResponseStream:
    """Translate one Granite stream while owning terminal persistence."""

    def __init__(
        self,
        *,
        granite_stream,
        request_body,
        interaction,
        current_messages,
        retained_history,
        store_response,
        owner_scope,
        use_web_history,
        conversation_id,
        user_id,
        user_message_id,
        chat_user_context,
        previous_response_id,
    ):
        self.granite_stream = granite_stream
        self.request_body = request_body
        self.tools = active_tools(request_body, INFERENCE_MODEL)
        self.interaction = interaction
        self.current_messages = current_messages
        self.retained_history = retained_history
        self.store_response = store_response
        self.owner_scope = owner_scope
        self.use_web_history = use_web_history
        self.conversation_id = conversation_id
        self.user_id = user_id
        self.user_message_id = user_message_id
        self.chat_user_context = chat_user_context
        self.previous_response_id = previous_response_id
        self.response_id = f"resp_{uuid4().hex}"
        self.message_id = f"msg_{uuid4().hex}"
        self.created_at = int(time.time())
        self.sequence_number = 0
        self.output_parts = []
        self.model_metrics = {}
        self.assistant_message_id = None
        self._iterated = False
        self._closed = False
        self._terminal_recorded = False
        self._response_context_saved = False
        self._completion_frame_emitted = False
        self._delivery_recorded = False

    @property
    def output_text(self):
        return "".join(self.output_parts)

    def _mark_web_message_failed(self):
        if not self.user_message_id:
            return
        try:
            update_message_status(
                self.conversation_id,
                self.user_id,
                self.user_message_id,
                "failed",
            )
            if self.assistant_message_id:
                update_message_status(
                    self.conversation_id,
                    self.user_id,
                    self.assistant_message_id,
                    "failed",
                )
            elif self.output_text:
                self.assistant_message_id = save_message(
                    conversation_id=self.conversation_id,
                    user_id=self.user_id,
                    role="assistant",
                    turn_id=self.interaction["request_id"],
                    content=self.output_text,
                    model=INFERENCE_MODEL,
                    user_context=self.chat_user_context,
                    status="failed",
                )
        except Exception as error:
            app.logger.warning(
                "chat.stream_failure_persistence_failed request_id=%s error_type=%s",
                self.interaction.get("request_id"),
                type(error).__name__,
            )

    def _record_failure(
        self,
        *,
        message,
        code,
        error_type,
        error_stage,
        outcome="failed",
    ):
        if self._terminal_recorded:
            return
        self._mark_web_message_failed()
        # A disconnect or truncated stream can lose the final queue report.
        # A validated provider start or text delta still proves admission.
        if self.output_parts or getattr(self.granite_stream, "inference_started", False) is True:
            self.interaction["inference_started"] = True
        response_payload = api_error(
            message,
            error_type="server_error",
            code=code,
        )
        if self.output_text:
            response_payload["output_text"] = self.output_text
        if self.conversation_id is not None:
            response_payload["conversation_id"] = self.conversation_id
            response_payload["message_stored"] = bool(self.user_message_id)
        finish_telemetry_interaction(
            self.interaction,
            outcome,
            self.model_metrics,
            response_payload=response_payload,
            http_status=200,
            error_stage=error_stage,
            error_type=error_type,
            additional_fields=telemetry_model_fields(
                self.request_body,
                self.model_metrics,
            ),
        )
        self._terminal_recorded = True
        release_web_turn(self.interaction)

    def _complete(self, terminal_event):
        self.model_metrics = extract_granite_telemetry({
            "telemetry": terminal_event["telemetry"],
        })
        assistant_reply = self.output_text
        incomplete = self.model_metrics.get("stop_reason") == "length"
        try:
            calls = completed_tool_calls(terminal_event, self.tools, self.request_body.get("parallel_tool_calls", True),
                                         self.model_metrics.get("stop_reason"))
        except ToolError as error:
            raise PublicStreamFinalizationError("Invalid model response.", "invalid_model_response", "bad_response") from error
        if ((not assistant_reply.strip() and not incomplete and not calls)
                or not bridge_reasoning_matches(self.request_body, terminal_event["metadata"])):
            raise PublicStreamFinalizationError(
                "Granite returned an invalid response.",
                "invalid_model_response",
                "bad_response",
            )

        if self.use_web_history:
            renew_web_turn(self.interaction)
            update_message_status(
                self.conversation_id,
                self.user_id,
                self.user_message_id,
                "failed" if incomplete else "sent",
            )
            if assistant_reply.strip():
                self.assistant_message_id = save_message(
                    conversation_id=self.conversation_id,
                    user_id=self.user_id,
                    role="assistant",
                    turn_id=self.interaction["request_id"],
                    content=assistant_reply,
                    model=self.granite_stream.model,
                    user_context=self.chat_user_context,
                    status="failed" if incomplete else "sent",
                )

        response_payload = build_response_payload(
            assistant_reply,
            self.request_body,
            self.model_metrics,
            response_id=self.response_id,
            message_id=self.message_id,
            created_at=self.created_at,
        )
        append_response_calls(response_payload, calls)
        if self.previous_response_id:
            response_payload["previous_response_id"] = self.previous_response_id
        if self.conversation_id is not None:
            response_payload["conversation_id"] = self.conversation_id

        if incomplete and self.use_web_history:
            response_payload["message_stored"] = bool(self.user_message_id)

        if self.store_response and not self.use_web_history:
            try:
                store_completed_response(
                    response_payload, self.owner_scope, self.retained_history, self.current_messages,
                )
            except Exception as error:
                app.logger.warning(
                    "chat.context_unavailable request_id=%s error_type=%s",
                    self.interaction.get("request_id"), type(error).__name__,
                )
                raise PublicStreamFinalizationError(
                    CONTEXT_ERROR_MESSAGE, CONTEXT_ERROR_CODE, CONTEXT_ERROR_CODE, "conversation",
                ) from error
            self._response_context_saved = True

        additional_fields = telemetry_model_fields(
            self.request_body,
            self.model_metrics,
            terminal_event["metadata"],
        )
        additional_fields["delivery"] = {"status": "pending"}
        persisted = finish_telemetry_interaction(
            self.interaction,
            "failed" if incomplete else "completed",
            self.model_metrics,
            response_payload=response_payload,
            http_status=200,
            error_stage="generation" if incomplete else None,
            error_type="max_output_tokens" if incomplete else None,
            additional_fields=additional_fields,
        )
        if REQUIRE_REQUEST_LOGGING and not persisted:
            if self._response_context_saved:
                try:
                    delete_response_context(self.response_id, self.owner_scope)
                    self._response_context_saved = False
                except Exception as error:
                    app.logger.warning(
                        "chat.stream_context_cleanup_failed request_id=%s error_type=%s",
                        self.interaction.get("request_id"),
                        type(error).__name__,
                    )
            raise PublicStreamFinalizationError(
                "Request logging is unavailable.",
                "request_logging_unavailable",
                "request_persistence_failed",
                "telemetry",
            )
        self._terminal_recorded = True
        # Another turn can safely start once history and audit are final, even
        # if the client hasn't drained or closed the last SSE frames yet.
        release_web_turn(self.interaction)
        return response_payload

    def _record_delivery(self):
        if self._delivery_recorded or not self._terminal_recorded:
            return
        status = (
            "completed"
            if self._completion_frame_emitted
            else "client_disconnected"
        )
        record_stream_delivery(self.interaction, status)
        self._delivery_recorded = True

    def _error_frame(self, message, code, error_type, error_stage, outcome="failed"):
        self._record_failure(
            message=message,
            code=code,
            error_type=error_type,
            error_stage=error_stage,
            outcome=outcome,
        )
        event = build_stream_error_event(
            message,
            code,
            self.sequence_number,
        )
        self.sequence_number += 1
        return encode_sse_event(event)

    def __iter__(self):
        if self._iterated:
            raise RuntimeError("A public response stream can only be consumed once.")
        self._iterated = True
        try:
            prefix = build_text_stream_prefix(
                self.response_id,
                self.message_id,
                self.created_at,
                PUBLIC_MODEL,
                reasoning=public_reasoning(self.request_body),
                request_body=self.request_body,
            )
            text_open = not self.tools
            for event in (prefix if text_open else prefix[:2]):
                self.sequence_number += 1
                yield encode_sse_event(event)

            terminal_seen = False
            for granite_event in self.granite_stream:
                if self.use_web_history and time.time() >= self.interaction.get("renew_turn_at", math.inf):
                    renew_web_turn(self.interaction)
                if granite_event is GRANITE_STREAM_HEARTBEAT:
                    # SSE comments are ignored by clients but force each proxy
                    # layer to observe a downstream disconnect while queued.
                    yield ": keepalive\n\n"
                    continue
                event_type = granite_event["type"]
                if event_type == "delta":
                    text = granite_event["text"]
                    self.output_parts.append(text)
                    if not text_open:
                        if not text.strip():
                            continue
                        for opening in prefix[2:]:
                            self.sequence_number += 1
                            yield encode_sse_event(opening)
                        text_open = True
                        text = self.output_text
                    event = build_text_delta_event(
                        self.message_id,
                        text,
                        self.sequence_number,
                    )
                    self.sequence_number += 1
                    yield encode_sse_event(event)
                    continue

                terminal_seen = True
                if isinstance(granite_event.get("telemetry"), dict):
                    self.model_metrics = extract_granite_telemetry({
                        "telemetry": granite_event["telemetry"],
                    })
                if event_type == "completed":
                    try:
                        response_payload = self._complete(granite_event)
                    except ConversationBusy:
                        raise
                    except PublicStreamFinalizationError as error:
                        yield self._error_frame(
                            error.message,
                            error.code,
                            error.error_type,
                            error.stage,
                        )
                        return
                    except Exception as error:
                        app.logger.error(
                            "chat.stream_completion_failed request_id=%s error_type=%s",
                            self.interaction.get("request_id"),
                            type(error).__name__,
                        )
                        yield self._error_frame(
                            "Internal server error.",
                            "internal_error",
                            type(error).__name__,
                            "internal",
                        )
                        return

                    if not text_open and any(item["type"] == "message" for item in response_payload["output"]):
                        for opening in prefix[2:]:
                            self.sequence_number += 1
                            yield encode_sse_event(opening)
                        if self.output_text:
                            yield encode_sse_event(build_text_delta_event(self.message_id, self.output_text, self.sequence_number))
                            self.sequence_number += 1
                    for event in build_text_stream_suffix(
                        response_payload,
                        self.message_id,
                        response_payload["output_text"],
                        self.sequence_number,
                    ):
                        if event.get("type") in {"response.completed", "response.incomplete"}:
                            self._completion_frame_emitted = True
                        self.sequence_number += 1
                        yield encode_sse_event(event)
                    return

                if event_type == "error":
                    granite_error_type = granite_event["error"]["type"]
                    if granite_error_type == "model_timeout":
                        failure_type = "timeout"
                    elif granite_error_type == "model_busy":
                        failure_type = "busy"
                    elif granite_error_type == "invalid_model_response":
                        failure_type = "bad_response"
                    else:
                        failure_type = "model_error"
                else:
                    failure_type = "cancelled"
                message, code, stage, outcome = stream_failure_details(failure_type)
                yield self._error_frame(
                    message,
                    code,
                    failure_type,
                    stage,
                    outcome,
                )
                return

            if not terminal_seen:
                message, code, stage, outcome = stream_failure_details("bad_response")
                yield self._error_frame(
                    message,
                    code,
                    "bad_response",
                    stage,
                    outcome,
                )
        except ConversationBusy:
            yield self._error_frame(
                "This conversation has moved on. Reload it before retrying.",
                "conversation_busy", "conversation_busy", "conversation",
            )
        except GraniteStreamError as error:
            message, code, stage, outcome = stream_failure_details(error.kind)
            yield self._error_frame(
                message,
                code,
                error.kind,
                stage,
                outcome,
            )
        except GeneratorExit:
            self._record_failure(
                message="Client disconnected.",
                code="client_disconnected",
                error_type="client_disconnected",
                error_stage="client",
                outcome="failed",
            )
            raise
        except Exception as error:
            app.logger.error(
                "chat.stream_failed request_id=%s error_type=%s",
                self.interaction.get("request_id"),
                type(error).__name__,
            )
            yield self._error_frame(
                "Internal server error.",
                "internal_error",
                type(error).__name__,
                "internal",
            )
        finally:
            self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if not self._terminal_recorded:
                self._record_failure(
                    message="Client disconnected.",
                    code="client_disconnected",
                    error_type="client_disconnected",
                    error_stage="client",
                    outcome="failed",
                )
            else:
                self._record_delivery()
        finally:
            release_web_turn(self.interaction)
            self.granite_stream.close()


def public_streaming_response(**stream_arguments):
    stream_body = PublicResponseStream(**stream_arguments)
    headers = dict(SSE_RESPONSE_HEADERS)
    request_id = stream_arguments["interaction"].get("request_id")
    if request_id:
        headers["x-request-id"] = request_id
        headers["X-Rocky-Request-Id"] = request_id
    if stream_arguments.get("use_web_history"):
        conversation_id = stream_arguments.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            headers["X-Rocky-Conversation-Id"] = conversation_id
        headers["X-Rocky-Message-Stored"] = str(
            bool(stream_arguments.get("user_message_id"))
        ).lower()
    return Response(
        stream_body,
        status=200,
        content_type=SSE_CONTENT_TYPE,
        headers=headers,
    )


if __name__ == "__main__":
    app.run(
        host=CHAT_API_HOST,
        port=CHAT_API_PORT,
        debug=APP_ENV == "development",
        use_reloader=False,
    )
