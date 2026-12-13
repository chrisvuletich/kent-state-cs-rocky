"""Reserve IDs before insertion. Gaps are safe; recycling an ID is not."""
from mongita.collection import Collection as MongitaCollection
from mongita.errors import DuplicateKeyError as LocalDuplicate
from pymongo.errors import DuplicateKeyError

from rocky_common.course_keys import is_integer


def course_high_water(db):
    highest = 0
    for name, field in (("courses", "id"), ("api_keys", "course_id"),
                        ("api_history", "course_id"), ("telemetry_interactions", "course.course_id")):
        collection = db[name]
        if isinstance(collection, MongitaCollection):
            rows = collection.find({})
        else:
            rows = collection.find({field: {"$type": ["int", "long"]}}, {field: 1}).sort(field, -1).limit(1)
        for row in rows:
            value = (row.get("course") or {}).get("course_id") if "." in field else row.get(field)
            if is_integer(value):
                highest = max(highest, int(value))
    return highest


def reserve_course_id(db, requested=None):
    counters = db["counters"]
    # A partial restore may leave an older counter alongside newer records.
    floor = course_high_water(db)
    for _ in range(32):
        row = counters.find_one({"_id": "course_id"})
        if not row:
            try:
                counters.insert_one({"_id": "course_id", "value": floor})
            except (LocalDuplicate, DuplicateKeyError):
                pass
            continue
        last = row.get("value")
        if not is_integer(last) or last < 0:
            raise ValueError("Invalid course counter. Run check-data.")
        floor = max(last, floor)
        value = floor + 1 if requested is None else requested
        if not is_integer(value) or not floor < value <= 2**53 - 1:
            raise ValueError("Course ID must be a new positive integer above all reserved IDs.")
        if counters.update_one({"_id": "course_id", "value": last},
                               {"$set": {"value": value}}).matched_count:
            return value
    raise RuntimeError("Could not reserve a course ID.")
