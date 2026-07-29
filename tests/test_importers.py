from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from open_sport_api.db import init_db
from open_sport_api.importers import (
    backfill_activity_bounds,
    canonical_sport_type,
    cleanup_backcountry_gear,
    fit_file_paths,
    import_zepp,
    is_remote_source,
    normalize_sport_type,
    remote_zepp_fit_source,
    sync_garmin,
    update_activity_gear,
    update_activity_missing_summary,
    update_activity_from_garmin_raw,
    _strava_row_to_activity,
)


class ZeppImportPathTests(unittest.TestCase):
    def test_is_remote_source_ignores_windows_drive_paths(self) -> None:
        self.assertFalse(is_remote_source(r"C:\Users\fit\activity.fit"))
        self.assertTrue(is_remote_source("root@10.0.0.1:/home/fit/Zepp"))

    def test_remote_directory_sources_are_limited_to_fit_files(self) -> None:
        self.assertEqual(
            remote_zepp_fit_source("root@10.0.0.1:/home/fit/Zepp"),
            "root@10.0.0.1:/home/fit/Zepp/*.fit*",
        )
        self.assertEqual(
            remote_zepp_fit_source("root@10.0.0.1:/home/fit/Zepp/activity.fit"),
            "root@10.0.0.1:/home/fit/Zepp/activity.fit",
        )

    def test_fit_file_paths_recurses_and_filters_fit_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "nested"
            nested.mkdir()
            fit = root / "activity.fit"
            gz_fit = nested / "activity.fit.gz"
            tcx = nested / "activity.tcx"
            fit.write_bytes(b"fit")
            gz_fit.write_bytes(b"fit.gz")
            tcx.write_text("tcx", encoding="utf-8")

            self.assertEqual(fit_file_paths(root), [fit, gz_fit])

    def test_existing_zepp_source_is_skipped_without_parsing_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fit = Path(tmp) / "existing.fit"
            fit.write_bytes(b"not a valid FIT file")
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            init_db(conn)
            conn.execute(
                """
                INSERT INTO activities (activity_uid, numeric_id, name, commute, private)
                VALUES ('activity-1', 1, 'Existing activity', 0, 0)
                """
            )
            conn.execute(
                """
                INSERT INTO activity_sources (
                    activity_uid, source, source_filename, source_identity_key
                )
                VALUES ('activity-1', 'zepp', 'existing.fit', 'zepp:existing.fit')
                """
            )
            changes_before = conn.total_changes

            counts = import_zepp(conn, tmp)

            self.assertEqual(
                counts,
                {"inserted": 0, "updated": 0, "skipped": 1, "warnings": 0},
            )
            self.assertEqual(conn.total_changes, changes_before)

    def test_remote_new_only_copies_only_unseen_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            init_db(conn)
            conn.execute(
                """
                INSERT INTO activities (activity_uid, numeric_id, name, commute, private)
                VALUES ('activity-1', 1, 'Existing activity', 0, 0)
                """
            )
            conn.execute(
                """
                INSERT INTO activity_sources (
                    activity_uid, source, source_filename, source_identity_key
                )
                VALUES ('activity-1', 'zepp', 'existing.fit', 'zepp:existing.fit')
                """
            )

            with (
                patch(
                    "open_sport_api.importers.list_remote_zepp_files",
                    return_value=["/home/fit/zepp/existing.fit", "/home/fit/zepp/new.fit"],
                ),
                patch("open_sport_api.importers.copy_remote_zepp_file") as copy_file,
                patch("open_sport_api.importers.import_file") as import_file,
            ):
                counts = import_zepp(conn, "root@example:/home/fit/zepp", inbox=tmp)

            copy_file.assert_called_once_with(
                "root@example:/home/fit/zepp",
                "/home/fit/zepp/new.fit",
                Path(tmp),
            )
            import_file.assert_called_once_with(conn, Path(tmp) / "new.fit", source="zepp")
            self.assertEqual(
                counts,
                {"inserted": 1, "updated": 0, "skipped": 1, "warnings": 0},
            )

    def test_remote_new_only_imports_pending_inbox_file_before_listing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pending = Path(tmp) / "pending.fit"
            pending.write_bytes(b"pending")
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            init_db(conn)

            with (
                patch("open_sport_api.importers.import_file") as import_file,
                patch("open_sport_api.importers.list_remote_zepp_files", return_value=[]),
            ):
                counts = import_zepp(conn, "root@example:/home/fit/zepp", inbox=tmp)

            import_file.assert_called_once_with(conn, pending, source="zepp")
            self.assertEqual(counts["inserted"], 1)

    def test_canonical_sport_type_matches_german_strava_run_to_fit_run(self) -> None:
        self.assertEqual(canonical_sport_type("Lauf"), canonical_sport_type("Run"))


class StravaGearImportTests(unittest.TestCase):
    def test_backcountry_ignores_default_bike_but_preserves_explicit_equipment(self) -> None:
        bike_row = self._row("Skitouren", bike_id="3691324.0")
        equipment_row = self._row("Skitouren", equipment_id="3510406.0")

        self.assertIsNone(_strava_row_to_activity(bike_row)["gear_id"])
        self.assertEqual(_strava_row_to_activity(equipment_row)["gear_id"], "3510406")

    def test_cycling_uses_bike_assignment(self) -> None:
        activity = _strava_row_to_activity(self._row("Radfahrt", bike_id="3691324.0"))

        self.assertEqual(activity["sport_type"], "Ride")
        self.assertEqual(activity["gear_id"], "3691324")

    @staticmethod
    def _row(sport_type: str, bike_id: str = "", equipment_id: str = "") -> list[str]:
        values = [""] * 103
        values[3] = sport_type
        values[68] = bike_id
        values[69] = equipment_id
        return values

    def test_missing_gear_clears_stale_name(self) -> None:
        conn = GarminSportTypeTests._activity_db("Skitouren")
        conn.execute(
            "UPDATE activities SET gear_id = '3691324', gear_name = 'Cube' WHERE activity_uid = 'activity-1'"
        )

        update_activity_gear(conn, "activity-1", None, None)

        row = conn.execute("SELECT gear_id, gear_name FROM activities").fetchone()
        self.assertEqual(tuple(row), (None, None))


class GarminSportTypeTests(unittest.TestCase):
    def test_normalize_sport_type_maps_garmin_keys_to_canonical_names(self) -> None:
        self.assertEqual(normalize_sport_type("walking"), "Walk")
        self.assertEqual(normalize_sport_type("cycling"), "Ride")
        self.assertEqual(normalize_sport_type("running"), "Run")

    def test_normalize_sport_type_keeps_existing_strava_german_mappings(self) -> None:
        self.assertEqual(normalize_sport_type("Spaziergang"), "Walk")

    def test_garmin_raw_sport_type_overrides_fit_derived_sport_type(self) -> None:
        conn = self._activity_db("Ride")

        update_activity_from_garmin_raw(
            conn,
            "activity-1",
            {"activityName": "München Mittagspause", "activityType": {"typeKey": "walking"}},
            "23508318293_München_Mittagspause.fit",
        )

        sport_type = conn.execute("SELECT sport_type FROM activities WHERE activity_uid = ?", ("activity-1",)).fetchone()[0]
        self.assertEqual(sport_type, "Walk")

    def test_garmin_raw_missing_sport_type_preserves_existing_sport_type(self) -> None:
        conn = self._activity_db("Ride")

        update_activity_from_garmin_raw(conn, "activity-1", {"activityName": "Activity"}, "activity.fit")

        sport_type = conn.execute("SELECT sport_type FROM activities WHERE activity_uid = ?", ("activity-1",)).fetchone()[0]
        self.assertEqual(sport_type, "Ride")

    @staticmethod
    def _activity_db(sport_type: str) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        init_db(conn)
        conn.execute(
            """
            INSERT INTO activities (activity_uid, numeric_id, name, sport_type, commute, private)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("activity-1", 1, "Activity", sport_type, 0, 0),
        )
        return conn


class GarminSyncTests(unittest.TestCase):
    def test_existing_garmin_source_is_skipped_without_updating_or_downloading(self) -> None:
        conn = GarminSportTypeTests._activity_db("Run")
        self.addCleanup(conn.close)
        conn.execute(
            """
            INSERT INTO activity_sources (
                activity_uid, source, source_activity_id, source_filename,
                source_identity_key, raw_payload_json
            )
            VALUES (
                'activity-1', 'garmin', '123', 'original.fit',
                'garmin:123', '{"original": true}'
            )
            """
        )
        client = MagicMock()
        client.get_activities.return_value = [
            {
                "activityId": 123,
                "activityName": "Changed remotely",
                "activityType": {"typeKey": "walking"},
            }
        ]

        with patch("garminconnect.Garmin", return_value=client):
            counts = sync_garmin(conn, download_dir=".", tokenstore="tokens")

        self.assertEqual(
            counts,
            {"inserted": 0, "updated": 0, "skipped": 1, "warnings": 0},
        )
        activity = conn.execute(
            "SELECT name, sport_type FROM activities WHERE activity_uid = 'activity-1'"
        ).fetchone()
        self.assertEqual(tuple(activity), ("Activity", "Run"))
        raw_payload = conn.execute(
            "SELECT raw_payload_json FROM activity_sources WHERE source_identity_key = 'garmin:123'"
        ).fetchone()[0]
        self.assertEqual(raw_payload, '{"original": true}')
        client.download_activity.assert_not_called()


class MissingSummaryUpdateTests(unittest.TestCase):
    def test_fills_missing_speeds_without_overwriting_existing_values(self) -> None:
        conn = GarminSportTypeTests._activity_db("Run")
        conn.execute(
            "UPDATE activities SET max_speed_mps = ? WHERE activity_uid = ?",
            (5.0, "activity-1"),
        )

        update_activity_missing_summary(
            conn,
            "activity-1",
            {"average_speed_mps": 3.3, "max_speed_mps": 4.0},
        )

        row = conn.execute(
            "SELECT average_speed_mps, max_speed_mps FROM activities WHERE activity_uid = ?",
            ("activity-1",),
        ).fetchone()
        self.assertEqual(row["average_speed_mps"], 3.3)
        self.assertEqual(row["max_speed_mps"], 5.0)

    def test_expands_existing_bounds_in_all_directions(self) -> None:
        conn = GarminSportTypeTests._activity_db("Run")
        update_activity_missing_summary(
            conn,
            "activity-1",
            {
                "bbox_north_lat": 50.2,
                "bbox_east_lon": 7.2,
                "bbox_south_lat": 50.0,
                "bbox_west_lon": 7.0,
            },
        )
        update_activity_missing_summary(
            conn,
            "activity-1",
            {
                "bbox_north_lat": 50.1,
                "bbox_east_lon": 7.4,
                "bbox_south_lat": 49.8,
                "bbox_west_lon": 7.1,
            },
        )

        row = conn.execute(
            "SELECT bbox_north_lat, bbox_east_lon, bbox_south_lat, bbox_west_lon FROM activities"
        ).fetchone()
        self.assertEqual(tuple(row), (50.2, 7.4, 49.8, 7.0))


class BoundsBackfillTests(unittest.TestCase):
    def test_combines_multiple_files_for_one_activity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = [root / "one.gpx", root / "two.gpx"]
            paths[0].write_text(self._gpx([(50.0, 7.0), (50.2, 7.2)]), encoding="utf-8")
            paths[1].write_text(self._gpx([(49.8, 7.1), (50.1, 7.4)]), encoding="utf-8")
            conn = GarminSportTypeTests._activity_db("Run")
            for path in paths:
                conn.execute(
                    """
                    INSERT INTO activity_files (activity_uid, source, local_path, file_format)
                    VALUES ('activity-1', 'test', ?, 'gpx')
                    """,
                    (str(path),),
                )

            counts = backfill_activity_bounds(conn, workers=1)

            row = conn.execute(
                "SELECT bbox_north_lat, bbox_east_lon, bbox_south_lat, bbox_west_lon FROM activities"
            ).fetchone()
            self.assertEqual(tuple(row), (50.2, 7.4, 49.8, 7.0))
            self.assertEqual(counts["updated"], 1)

    @staticmethod
    def _gpx(points: list[tuple[float, float]]) -> str:
        trackpoints = "".join(f'<trkpt lat="{lat}" lon="{lon}" />' for lat, lon in points)
        return f'<gpx version="1.1"><trk><trkseg>{trackpoints}</trkseg></trk></gpx>'


class BackcountryGearCleanupTests(unittest.TestCase):
    def test_cleanup_clears_non_cycling_bikes_but_preserves_cycling_and_shoes(self) -> None:
        conn = GarminSportTypeTests._activity_db("Skitouren")
        conn.execute("INSERT INTO gear (id, name, type) VALUES ('bike-1', 'Bike', 'bike')")
        conn.execute("INSERT INTO gear (id, name, type) VALUES ('shoe-1', 'Shoe', 'shoe')")
        conn.execute("UPDATE activities SET gear_id = 'bike-1', gear_name = 'Bike'")
        conn.execute(
            "INSERT INTO activities (activity_uid, numeric_id, name, sport_type, gear_id, gear_name, commute, private) "
            "VALUES ('activity-2', 2, 'Activity 2', 'Skitouren', 'shoe-1', 'Shoe', 0, 0)"
        )
        conn.execute(
            "INSERT INTO activities (activity_uid, numeric_id, name, sport_type, gear_id, gear_name, commute, private) "
            "VALUES ('activity-3', 3, 'Activity 3', 'Radfahrt', 'bike-1', 'Bike', 0, 0)"
        )

        self.assertEqual(cleanup_backcountry_gear(conn), 1)
        rows = conn.execute(
            "SELECT gear_id, gear_name FROM activities ORDER BY numeric_id"
        ).fetchall()
        self.assertEqual(
            [tuple(row) for row in rows],
            [(None, None), ("shoe-1", "Shoe"), ("bike-1", "Bike")],
        )

    def test_cleanup_preserves_legacy_cycling_labels(self) -> None:
        conn = GarminSportTypeTests._activity_db("road_biking")
        conn.execute("INSERT INTO gear (id, name, type) VALUES ('bike-1', 'Bike', 'bike')")
        conn.execute("UPDATE activities SET gear_id = 'bike-1', gear_name = 'Bike'")

        self.assertEqual(cleanup_backcountry_gear(conn), 0)
        row = conn.execute("SELECT gear_id, gear_name FROM activities").fetchone()
        self.assertEqual(tuple(row), ("bike-1", "Bike"))

if __name__ == "__main__":
    unittest.main()
