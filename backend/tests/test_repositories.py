from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from backend.app.database import initialize_database
from backend.app.repositories import logs, plans


SEOUL = timezone(timedelta(hours=9), name="Asia/Seoul")


def plan_data(departure_at: datetime) -> dict:
    duration = 600
    return {
        "institution_type": "pharmacy",
        "institution_id": "TEST-H123",
        "institution_name": "테스트약국",
        "institution_address": "경기 성남시 테스트로 1",
        "visit_date": departure_at.date(),
        "origin_name": "성남 판교역 신분당선",
        "origin_longitude": 127.11119782955879,
        "origin_latitude": 37.39477752734142,
        "destination_longitude": 127.115,
        "destination_latitude": 37.397,
        "departure_at": departure_at,
        "expected_arrival_at": departure_at + timedelta(seconds=duration),
        "travel_duration_seconds": duration,
        "operation_start": departure_at.replace(hour=9, minute=0),
        "operation_end": departure_at.replace(hour=23, minute=0),
        "selection_reason": "운영시간 내 도착 예상",
    }


class TravelModeMigrationTests(unittest.TestCase):
    def test_existing_plans_become_driving_plans(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as folder:
            database_path = Path(folder) / "old.db"
            # A database created before the travel_mode column existed.
            connection = sqlite3.connect(database_path)
            connection.execute(
                "CREATE TABLE visit_plans (id INTEGER PRIMARY KEY AUTOINCREMENT, institution_type TEXT NOT NULL, "
                "institution_id TEXT, institution_name TEXT NOT NULL, institution_address TEXT NOT NULL, "
                "visit_date TEXT NOT NULL, origin_name TEXT NOT NULL, origin_longitude REAL NOT NULL, "
                "origin_latitude REAL NOT NULL, destination_longitude REAL NOT NULL, "
                "destination_latitude REAL NOT NULL, departure_at TEXT NOT NULL, expected_arrival_at TEXT NOT NULL, "
                "travel_duration_seconds INTEGER NOT NULL, operation_start TEXT, operation_end TEXT, "
                "selection_reason TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO visit_plans (institution_type, institution_name, institution_address, visit_date, "
                "origin_name, origin_longitude, origin_latitude, destination_longitude, destination_latitude, "
                "departure_at, expected_arrival_at, travel_duration_seconds, selection_reason, created_at, updated_at) "
                "VALUES ('pharmacy', '옛약국', '주소', '2026-11-19', '판교역', 127.1, 37.3, 127.2, 37.4, "
                "'2026-11-19T21:00:00+09:00', '2026-11-19T21:10:00+09:00', 600, '근거', 'now', 'now')"
            )
            connection.commit()
            connection.close()

            initialize_database(database_path)
            departure = datetime(2026, 11, 20, 21, 0, tzinfo=SEOUL)
            walked = plans.create_plan(database_path, {**plan_data(departure), "travel_mode": "walk"})

            self.assertEqual(plans.get_plan(database_path, 1)["travel_mode"], "car")
            self.assertEqual(walked["travel_mode"], "walk")


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp.name) / "planner.db"
        initialize_database(self.database_path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_plan_crud_and_overlap_detection(self) -> None:
        first_departure = datetime(2026, 11, 19, 21, 0, tzinfo=SEOUL)
        first = plans.create_plan(self.database_path, plan_data(first_departure))
        second = plans.create_plan(
            self.database_path, plan_data(first_departure + timedelta(minutes=5))
        )

        overlapping = plans.find_overlapping_plan_ids(
            self.database_path,
            visit_date=date(2026, 11, 19),
            departure_at=first_departure + timedelta(minutes=5),
            expected_arrival_at=first_departure + timedelta(minutes=15),
            exclude_plan_id=second["id"],
        )
        self.assertEqual(overlapping, [first["id"]])
        self.assertEqual(len(plans.list_plans(self.database_path)), 2)

        updated = plans.update_plan(
            self.database_path,
            first["id"],
            {"selection_reason": "수정한 선택 근거"},
        )
        self.assertEqual(updated["selection_reason"], "수정한 선택 근거")
        self.assertTrue(plans.delete_plan(self.database_path, first["id"]))
        self.assertIsNone(plans.get_plan(self.database_path, first["id"]))

    def test_log_payload_redacts_secret_like_fields(self) -> None:
        event = logs.record_event(
            self.database_path,
            session_id="session-1",
            event_type="tool.requested",
            stage="route",
            payload={"api_key": "do-not-store", "query": "판교역"},
        )
        self.assertEqual(event["payload"]["api_key"], "[REDACTED]")
        self.assertEqual(event["payload"]["query"], "판교역")
        self.assertEqual(len(logs.list_events(self.database_path)), 1)
        self.assertTrue(logs.delete_event(self.database_path, event["id"]))


if __name__ == "__main__":
    unittest.main()

