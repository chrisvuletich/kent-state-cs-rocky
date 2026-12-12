from __future__ import annotations

import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import manage
from mongita import MongitaClientDisk
from rocky_tools.database_counts import collect_database_counts, render_database_counts


class FakeCollection:
    def __init__(self, count: int):
        self.count = count
        self.queries: list[dict] = []

    def count_documents(self, query: dict) -> int:
        self.queries.append(query)
        return self.count


class DatabaseCountTests(unittest.TestCase):
    def test_inspection_rejects_invalid_target_before_connecting(self):
        with patch.object(manage, "load_command_environment", return_value=True), \
                patch("backend.storage.inspection_client") as connect, redirect_stderr(StringIO()):
            self.assertEqual(manage.main(["check-data", "--database", "../unknown"]), 2)
            connect.assert_not_called()

    def test_inspection_hides_driver_error_text(self):
        stderr = StringIO()
        with patch.object(manage, "load_command_environment", return_value=True), \
                patch("backend.config.get_settings", return_value=SimpleNamespace(
                    db_backend="mongodb", db_name="fixture")), \
                patch("backend.storage.inspection_client", side_effect=RuntimeError("sensitive")), \
                redirect_stderr(stderr):
            self.assertEqual(manage.main(["check-data"]), 2)
        self.assertNotIn("sensitive", stderr.getvalue())

    def test_counts_do_not_initialize_mongita_or_create_indexes(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture"
            settings = SimpleNamespace(db_backend="mongita", db_name="fixture", mongita_path=str(path))
            with patch.object(manage, "load_command_environment", return_value=True), \
                    patch("backend.config.get_settings", return_value=settings), \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                self.assertEqual(manage.main(["database-counts"]), 2)
                self.assertFalse(path.exists())
                client = MongitaClientDisk(str(path))
                client["fixture"]["users"].insert_one({"id": "one"})
                client.close()
                def snapshot():
                    return {p: p.stat().st_mtime_ns for p in path.rglob("*")}
                before = snapshot()
                self.assertEqual(manage.main(["database-counts"]), 0)
                self.assertEqual(snapshot(), before)
                self.assertEqual(manage.main(["check-data"]), 2)

    def test_counts_are_read_only_and_render_in_stable_order(self):
        collections = SimpleNamespace(
            users=FakeCollection(7),
            whitelist_users=FakeCollection(2),
            courses=FakeCollection(6),
            api_keys=FakeCollection(9),
            api_history=FakeCollection(11),
            telemetry_interactions=FakeCollection(15),
            telemetry_current=FakeCollection(1),
            telemetry_hardware=FakeCollection(20),
            conversations=FakeCollection(4),
            messages=FakeCollection(13),
            responses=FakeCollection(3),
            counters=FakeCollection(1),
        )

        counts = collect_database_counts(collections)

        self.assertEqual(
            [count.collection for count in counts],
            [
                "users",
                "whitelist_users",
                "courses",
                "api_keys",
                "api_history",
                "telemetry_interactions",
                "telemetry_current",
                "telemetry_hardware",
                "conversations",
                "messages",
                "responses",
                "counters",
            ],
        )
        self.assertEqual(sum(count.documents for count in counts), 92)
        self.assertTrue(
            all(collection.queries == [{}] for collection in vars(collections).values())
        )
        rendered = render_database_counts(counts)
        self.assertEqual(len(rendered), 12)
        self.assertIn("telemetry_interactions", rendered[5])
        self.assertTrue(rendered[5].endswith("15"))


if __name__ == "__main__":
    unittest.main()
