"""One-time database setup and API-only operations. No web server or user login."""
from datetime import datetime, timedelta, timezone
import argparse
import fcntl
import os
from pathlib import Path
import re
import sys

from dotenv import dotenv_values
from pymongo import MongoClient
from pymongo.errors import OperationFailure

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "rocky-backend"), str(ROOT)]
from backend.api_key_generator import generate_api_key_id, generate_api_key_pair
from backend.validation import validate_course_payload
from rocky_common.course_keys import key_is_active, owner_revision
from rocky_common.course_ids import reserve_course_id


def init_db(admin_password, app_uri):
    """Access control is already enabled. MongoDB only allows creating the first admin locally."""
    from urllib.parse import urlsplit
    options = dict(host="127.0.0.1", port=27017, serverSelectionTimeoutMS=15000)
    role = [{"role": "userAdminAnyDatabase", "db": "admin"}]
    # On a retry, authenticate first. Never reset a password or drop a user.
    def admin_client():
        return MongoClient(**options, username="rocky_users", password=admin_password, authSource="admin")

    try:
        with admin_client() as client:
            client.admin.command("ping")
    except OperationFailure as error:
        if error.code != 18:
            raise
        with MongoClient(**options) as local:
            local.admin.command("createUser", "rocky_users", pwd=admin_password, roles=role)
    with admin_client() as client:
        db = client.rocky_db
        if not db.command("usersInfo", "rocky_api")["users"]:
            db.command("createUser", "rocky_api", pwd=urlsplit(app_uri).password,
                       roles=[{"role": "readWrite", "db": "rocky_db"}])
    with MongoClient(app_uri, serverSelectionTimeoutMS=5000) as client:
        db = client.rocky_db
        with MongoClient(**options) as anonymous:
            try:
                anonymous.rocky_db.api_keys.find_one({}, {"_id": 1})
            except OperationFailure as error:
                if error.code != 13:
                    raise
            else:
                raise SystemExit("Refusing to use MongoDB without access control.")
        db.api_keys.create_index(
            [("course_id", 1), ("owner_type", 1), ("owner_id", 1), ("slot_index", 1)],
            unique=True, partialFilterExpression={"course_id": {"$exists": True}})
        db.courses.create_index("id", name="course_policy_id")
        print("Authenticated MongoDB application user and course-key index ready.")


def new_key(owner):
    plain, digest = generate_api_key_pair()
    return plain, dict(key_id=generate_api_key_id(), hash=digest, owner_type="person",
                       owner_id=owner, key_name="key-1", slot_index=1, is_active=True,
                       created=datetime.now(timezone.utc).isoformat())


def issue(db, course_id, instructor, student, name):
    for address in (instructor, student):
        if not re.fullmatch(r"[a-z0-9][a-z0-9._+-]*@kent\.edu", address):
            raise SystemExit("Use a Kent email address for both instructor and student.")
    if instructor == student or course_id < 1 or not name.strip():
        raise SystemExit("Provide a positive course ID, a name and a separate student email.")
    course = db.courses.find_one({"id": course_id})
    if not course:
        course, error = validate_course_payload({
            "id": course_id, "name": name, "instructor_id": instructor,
            "instructor_email": instructor, "members": [],
        })
        if error:
            raise SystemExit(error)
        reserve_course_id(db, course_id)
        course["api_only_bootstrap"] = True
        course["_id"] = db.courses.insert_one(course).inserted_id
    if not (course.get("api_only_bootstrap") and course.get("is_active") is True
            and course.get("instructor_email") == instructor and course.get("name") == name):
        raise SystemExit("Not an active matching API-only course. Existing course left unchanged.")
    owner = db.users.find_one({"email": student})
    uid = owner["id"] if owner else student
    if db.api_keys.find_one({"course_id": course_id, "owner_id": {"$in": [uid, student]}, "owner_type": "person"}):
        raise SystemExit("A key record already exists. No existing key was rotated or re-enabled.")
    if owner and owner.get("is_active", True) is not True:
        raise SystemExit("Student account disabled.")
    if not any(m.get("email") == student for m in course["members"]):
        member = {"email": student, "id": uid, "key_limit": 1, "enrollment_id": os.urandom(16).hex}
        update = db.courses.update_one(
            {"_id": course["_id"], "members": course["members"], "is_active": True},
            {"$push": {"members": member}, "$addToSet": {"student_ids": uid}})
        if update.modified_count != 1:
            raise SystemExit("Course changed during enrollment. Check the course and retry.")
    course = db.courses.find_one({"id": course_id})
    plain, record = new_key(uid)
    record["owner_revision"] = owner_revision(course, "person", uid)
    record.update(course_id=course_id, expire=None, account_revision=(owner or {}).get("account_revision", 0))
    if not key_is_active(record, db.courses, db.users):
        raise SystemExit("Course policy does not permit this key.")
    db.api_keys.insert_one(record)
    return plain


def smoke(db, base_url):
    from deployment_smoke import DeploymentSmoke, SmokeConfig
    plain, record = new_key("rocky-deployment-check")
    record["expire"] = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    db.api_keys.insert_one(record)
    try:
        client = DeploymentSmoke(SmokeConfig(base_url, plain, "qwen4-35b-a3b", 390, True))
        client.session.trust_env = False
        if client.request("GET", "/v1/models", allow_redirects=False).status_code != 401:
            raise SystemExit("Expected 401 for missing credentials.")

        def verify(*checks):
            for check in checks:
                if not check.passed:
                    raise SystemExit(f"Failed: {check.name}. Inspect the service logs.")
                print("PASS:", check.name, flush=True)

        discovery, limits, model = client.check_models()
        verify(discovery, limits)
        if not (model.supports_image_input and model.supports_streaming):
            raise SystemExit("Missing streaming or image capability.")
        verify(*client.check_generation(model))
        verify(*client.check_streaming_generation(model))
        verify(*client.check_image_generation(model))
        count = db.telemetry_interactions.count_documents(
            {"credential.key_id": record["key_id"], "operation": "responses.create", "outcome": "completed"})
        if count < 3:
            raise SystemExit("Could not confirm all three generations in telemetry.")
        print("PASS: audit records")
    finally:
        db.api_keys.update_one({"key_id": record["key_id"]},
                               {"$set": {"is_active": False, "revoked_at": datetime.now(timezone.utc).isoformat()}})


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("init-db")
    sub.add_parser("smoke")
    key = sub.add_parser("issue")
    key.add_argument("course_id", type=int)
    key.add_argument("course_name")
    key.add_argument("instructor")
    key.add_argument("student")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Run this utility with sudo.")
    uri = dotenv_values("/etc/rocky/backend.env", interpolate=False)["ROCKY_MONGODB_URI"]
    if args.action == "init-db":
        init_db(Path("/etc/rocky/mongo-admin.secret").read_text().strip(), uri)
        return
    with MongoClient(uri, serverSelectionTimeoutMS=5000) as client:
        if args.action == "smoke":
            smoke(client.rocky_db, "https://rocky.cs.kent.edu")
        else:
            if not sys.stdout.isatty():
                raise SystemExit("Use a private interactive terminal. Do not redirect keys to logs.")
            with open("/run/rocky-chat-api-installer.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                plain = issue(client.rocky_db, args.course_id, args.instructor.strip().lower(),
                              args.student.strip().lower(), args.course_name.strip())
                print("Student key (shown once):", plain)


if __name__ == "__main__":
    main()
