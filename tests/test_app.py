from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from open_sport_api.app import create_app
from open_sport_api.db import init_db


class FakeGarminClient:
    def __init__(self, activity_types=None, fail_name: bool = False) -> None:
        self.activity_types = activity_types or []
        self.fail_name = fail_name
        self.name_calls = []
        self.type_calls = []

    def get_activity_types(self):
        return self.activity_types

    def set_activity_name(self, activity_id, name):
        self.name_calls.append((activity_id, name))
        if self.fail_name:
            raise RuntimeError("Garmin unavailable")

    def set_activity_type(self, activity_id, type_id, type_key, parent_type_id):
        self.type_calls.append((activity_id, type_id, type_key, parent_type_id))


class ApiCompatibilityTests(unittest.TestCase):
    def test_activity_list_normalizes_localized_sport_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path, sport_type="Lauf")

            client = create_app(db_path).test_client()
            response = client.get("/api/v3/athlete/activities")

        self.assertEqual(response.status_code, 200)
        activity = response.get_json()[0]
        self.assertEqual(activity["type"], "Run")
        self.assertEqual(activity["sport_type"], "Run")

    def test_activity_detail_uses_root_type_for_specific_sport_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path, sport_type="GravelRide")

            client = create_app(db_path).test_client()
            response = client.get("/api/v3/activities/123")

        self.assertEqual(response.status_code, 200)
        activity = response.get_json()
        self.assertEqual(activity["type"], "Ride")
        self.assertEqual(activity["sport_type"], "GravelRide")

    def test_activity_durations_are_rounded_to_integer_seconds_in_list_and_detail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path, moving_time=10065.464, elapsed_time=3792.889)
            client = create_app(db_path).test_client()

            list_activity = client.get("/api/v3/athlete/activities").get_json()[0]
            detail_activity = client.get("/api/v3/activities/123").get_json()

            conn = sqlite3.connect(db_path)
            stored = conn.execute(
                "SELECT moving_time_s, elapsed_time_s FROM activities WHERE numeric_id = 123"
            ).fetchone()
            conn.close()

        for activity in (list_activity, detail_activity):
            self.assertEqual(activity["moving_time"], 10065)
            self.assertIsInstance(activity["moving_time"], int)
            self.assertEqual(activity["elapsed_time"], 3793)
            self.assertIsInstance(activity["elapsed_time"], int)
        self.assertEqual(stored, (10065.464, 3792.889))

    def test_activity_durations_keep_whole_seconds_and_nulls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path, moving_time=300.0, elapsed_time=None)
            client = create_app(db_path).test_client()

            list_activity = client.get("/api/v3/athlete/activities").get_json()[0]
            detail_activity = client.get("/api/v3/activities/123").get_json()

        for activity in (list_activity, detail_activity):
            self.assertEqual(activity["moving_time"], 300)
            self.assertIsInstance(activity["moving_time"], int)
            self.assertIsNone(activity["elapsed_time"])

    def test_activity_list_and_detail_return_bounding_box_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                UPDATE activities
                SET bbox_north_lat = 50.3, bbox_east_lon = 7.4,
                    bbox_south_lat = 49.9, bbox_west_lon = 7.0
                """
            )
            conn.commit()
            conn.close()
            client = create_app(db_path).test_client()

            list_activity = client.get("/api/v3/athlete/activities").get_json()[0]
            detail_activity = client.get("/api/v3/activities/123").get_json()

        expected = {
            "bbox_north_lat": 50.3,
            "bbox_east_lon": 7.4,
            "bbox_south_lat": 49.9,
            "bbox_west_lon": 7.0,
        }
        for activity in (list_activity, detail_activity):
            self.assertEqual({key: activity[key] for key in expected}, expected)

    def test_activity_api_returns_null_bounds_without_coordinates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path)
            activity = create_app(db_path).test_client().get("/api/v3/activities/123").get_json()

        self.assertIsNone(activity["bbox_north_lat"])
        self.assertIsNone(activity["bbox_east_lon"])
        self.assertIsNone(activity["bbox_south_lat"])
        self.assertIsNone(activity["bbox_west_lon"])

    def test_activity_streams_returns_requested_streams_keyed_by_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "open_sport.sqlite"
            gpx_path = root / "activity.gpx"
            gpx_path.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test">
  <trk><name>Activity</name><trkseg>
    <trkpt lat="50.0" lon="7.0"><ele>100.0</ele><time>2026-01-01T00:00:00Z</time></trkpt>
    <trkpt lat="50.0001" lon="7.0001"><ele>101.0</ele><time>2026-01-01T00:00:10Z</time></trkpt>
  </trkseg></trk>
</gpx>
""",
                encoding="utf-8",
            )
            self._insert_activity(db_path, file_path=gpx_path)

            client = create_app(db_path).test_client()
            response = client.get(
                "/api/v3/activities/123/streams?keys=latlng,distance,time,heartrate,altitude&key_by_type=true"
            )

        self.assertEqual(response.status_code, 200)
        streams = response.get_json()
        self.assertEqual(sorted(streams), ["altitude", "distance", "heartrate", "latlng", "time"])
        self.assertEqual(streams["latlng"]["data"], [[50.0, 7.0], [50.0001, 7.0001]])
        self.assertEqual(streams["time"]["data"], [0.0, 10.0])
        self.assertEqual(streams["altitude"]["data"], [100.0, 101.0])
        self.assertEqual(streams["heartrate"]["data"], [])

    def test_activity_streams_returns_404_for_missing_activity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            conn = sqlite3.connect(db_path)
            init_db(conn)
            conn.close()

            client = create_app(db_path).test_client()
            response = client.get("/api/v3/activities/404/streams?key_by_type=true")

        self.assertEqual(response.status_code, 404)

    def test_garmin_name_update_synchronizes_remote_and_cached_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path)
            self._insert_source(db_path, "garmin", "23594499628", {"activityName": "Activity"})
            garmin = FakeGarminClient()
            app = create_app(db_path)
            app.config["GARMIN_CLIENT_FACTORY"] = lambda: garmin

            response = app.test_client().patch(
                "/api/v3/activities/123",
                json={"name": "  Morning Ride  "},
            )

            conn = sqlite3.connect(db_path)
            stored_name = conn.execute("SELECT name FROM activities WHERE numeric_id = 123").fetchone()[0]
            raw_payload = json.loads(
                conn.execute("SELECT raw_payload_json FROM activity_sources WHERE source = 'garmin'").fetchone()[0]
            )
            conn.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["name"], "Morning Ride")
        self.assertEqual(garmin.name_calls, [("23594499628", "Morning Ride")])
        self.assertEqual(stored_name, "Morning Ride")
        self.assertEqual(raw_payload["activityName"], "Morning Ride")

    def test_garmin_sport_update_resolves_type_dto_and_updates_cached_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path, sport_type="Walk")
            self._insert_source(
                db_path,
                "garmin",
                "23594499628",
                {"activityType": {"typeId": 9, "typeKey": "walking", "parentTypeId": 17}},
            )
            garmin = FakeGarminClient(
                [{"typeId": 2, "typeKey": "cycling", "parentTypeId": 17}]
            )
            app = create_app(db_path)
            app.config["GARMIN_CLIENT_FACTORY"] = lambda: garmin

            response = app.test_client().put(
                "/api/v3/activities/123",
                json={"sport_type": "Ride"},
            )

            conn = sqlite3.connect(db_path)
            stored_sport = conn.execute("SELECT sport_type FROM activities WHERE numeric_id = 123").fetchone()[0]
            raw_payload = json.loads(
                conn.execute("SELECT raw_payload_json FROM activity_sources WHERE source = 'garmin'").fetchone()[0]
            )
            conn.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["sport_type"], "Ride")
        self.assertEqual(garmin.type_calls, [("23594499628", 2, "cycling", 17)])
        self.assertEqual(stored_sport, "Ride")
        self.assertEqual(raw_payload["activityType"]["typeKey"], "cycling")

    def test_garmin_failure_returns_502_and_preserves_local_activity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path)
            original_raw = {"activityName": "Activity"}
            self._insert_source(db_path, "garmin", "23594499628", original_raw)
            garmin = FakeGarminClient(fail_name=True)
            app = create_app(db_path)
            app.config["GARMIN_CLIENT_FACTORY"] = lambda: garmin

            response = app.test_client().patch(
                "/api/v3/activities/123",
                json={"name": "Remote failure"},
            )

            conn = sqlite3.connect(db_path)
            stored_name = conn.execute("SELECT name FROM activities WHERE numeric_id = 123").fetchone()[0]
            stored_raw = json.loads(
                conn.execute("SELECT raw_payload_json FROM activity_sources WHERE source = 'garmin'").fetchone()[0]
            )
            conn.close()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["message"], "Garmin Connect rejected the activity update")
        self.assertEqual(stored_name, "Activity")
        self.assertEqual(stored_raw, original_raw)

    def test_garmin_authentication_failure_returns_502_without_local_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path)
            self._insert_source(db_path, "garmin", "23594499628", {})
            app = create_app(db_path)

            def failed_login():
                raise RuntimeError("Expired tokens")

            app.config["GARMIN_CLIENT_FACTORY"] = failed_login
            response = app.test_client().patch(
                "/api/v3/activities/123",
                json={"name": "Unsynchronized"},
            )

            conn = sqlite3.connect(db_path)
            stored_name = conn.execute("SELECT name FROM activities WHERE numeric_id = 123").fetchone()[0]
            conn.close()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["message"], "Could not authenticate with Garmin Connect")
        self.assertEqual(stored_name, "Activity")

    def test_unknown_garmin_sport_returns_400_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path, sport_type="Walk")
            self._insert_source(db_path, "garmin", "23594499628", {})
            garmin = FakeGarminClient([])
            app = create_app(db_path)
            app.config["GARMIN_CLIENT_FACTORY"] = lambda: garmin

            response = app.test_client().patch(
                "/api/v3/activities/123",
                json={"sport_type": "RollerSki"},
            )

            conn = sqlite3.connect(db_path)
            stored_sport = conn.execute("SELECT sport_type FROM activities WHERE numeric_id = 123").fetchone()[0]
            conn.close()

        self.assertEqual(response.status_code, 400)
        self.assertIn("not supported", response.get_json()["message"])
        self.assertEqual(stored_sport, "Walk")
        self.assertEqual(garmin.type_calls, [])

    def test_non_garmin_activity_update_does_not_create_garmin_client(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "open_sport.sqlite"
            self._insert_activity(db_path)
            self._insert_source(db_path, "strava", "123", {})
            app = create_app(db_path)

            def unexpected_garmin_client():
                raise AssertionError("Garmin client should not be created")

            app.config["GARMIN_CLIENT_FACTORY"] = unexpected_garmin_client
            response = app.test_client().patch(
                "/api/v3/activities/123",
                json={"name": "Local name"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["name"], "Local name")

    @staticmethod
    def _insert_activity(
        db_path: Path,
        sport_type: str = "Ride",
        file_path: Path | None = None,
        moving_time: float | None = 300.0,
        elapsed_time: float | None = None,
    ) -> None:
        conn = sqlite3.connect(db_path)
        init_db(conn)
        conn.execute(
            """
            INSERT INTO activities (
                activity_uid, numeric_id, name, sport_type, commute, private,
                start_date_utc, start_date_local, distance_m, moving_time_s, elapsed_time_s
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "activity-1",
                123,
                "Activity",
                sport_type,
                0,
                0,
                "2026-01-01T00:00:00Z",
                "2026-01-01T01:00:00",
                1000.0,
                moving_time,
                elapsed_time,
            ),
        )
        if file_path is not None:
            conn.execute(
                """
                INSERT INTO activity_files (
                    activity_uid, source, local_path, file_format, size_bytes
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                ("activity-1", "test", str(file_path), file_path.suffix.lstrip("."), file_path.stat().st_size),
            )
        conn.commit()
        conn.close()

    @staticmethod
    def _insert_source(
        db_path: Path,
        source: str,
        source_activity_id: str,
        raw_payload: dict,
    ) -> None:
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            INSERT INTO activity_sources (
                activity_uid, source, source_activity_id, source_identity_key,
                raw_payload_json
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                "activity-1",
                source,
                source_activity_id,
                f"{source}:{source_activity_id}",
                json.dumps(raw_payload),
            ),
        )
        conn.commit()
        conn.close()


if __name__ == "__main__":
    unittest.main()
