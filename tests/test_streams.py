from __future__ import annotations

import gzip
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from open_sport_api.streams import empty_streams, parse_activity_file, stream_summary


class TcxParserTests(unittest.TestCase):
    def test_tcx_parser_accepts_leading_whitespace_before_xml_declaration(self) -> None:
        tcx = """          <?xml version="1.0" encoding="UTF-8"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
  <Activities>
    <Activity Sport="Biking">
      <Lap StartTime="2022-10-12T15:36:23Z">
        <Track>
          <Trackpoint>
            <Time>2022-10-12T15:36:23Z</Time>
            <Position>
              <LatitudeDegrees>50.9901</LatitudeDegrees>
              <LongitudeDegrees>7.1302</LongitudeDegrees>
            </Position>
            <AltitudeMeters>80.0</AltitudeMeters>
            <DistanceMeters>0.0</DistanceMeters>
          </Trackpoint>
          <Trackpoint>
            <Time>2022-10-12T15:36:33Z</Time>
            <Position>
              <LatitudeDegrees>50.9902</LatitudeDegrees>
              <LongitudeDegrees>7.1303</LongitudeDegrees>
            </Position>
            <AltitudeMeters>82.0</AltitudeMeters>
            <DistanceMeters>15.0</DistanceMeters>
          </Trackpoint>
        </Track>
      </Lap>
    </Activity>
  </Activities>
</TrainingCenterDatabase>
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "activity.tcx.gz"
            with gzip.open(path, "wt", encoding="utf-8") as file:
                file.write(tcx)

            streams = parse_activity_file(path)

        self.assertEqual(streams["latlng"], [[50.9901, 7.1302], [50.9902, 7.1303]])
        self.assertEqual(streams["distance"], [0.0, 15.0])


class FakeFitDataMessage:
    def __init__(self, name: str, **values) -> None:
        self.name = name
        self.fields = [SimpleNamespace(name=key, value=value) for key, value in values.items()]


class FakeFitReader:
    frames: list[FakeFitDataMessage] = []

    def __init__(self, _file) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        pass

    def __iter__(self):
        return iter(self.frames)


class FitParserTests(unittest.TestCase):
    def test_uses_enhanced_altitude_and_keeps_sensor_records_without_gps(self) -> None:
        start = datetime(2026, 7, 18, 16, 14, 47, tzinfo=timezone.utc)
        frames = [
            FakeFitDataMessage(
                "record",
                timestamp=start,
                distance=2.73,
                enhanced_altitude=67.4,
                heart_rate=103,
            ),
            FakeFitDataMessage(
                "record",
                timestamp=start + timedelta(seconds=1),
                position_lat=608164221,
                position_long=84731156,
                distance=5.82,
                enhanced_altitude=67.6,
                heart_rate=104,
            ),
        ]

        streams = self._parse_frames(frames)

        self.assertEqual(len(streams["latlng"]), 1)
        self.assertEqual(streams["time"], [0.0, 1.0])
        self.assertEqual(streams["distance"], [2.73, 5.82])
        self.assertEqual(streams["altitude"], [67.4, 67.6])
        self.assertEqual(streams["heartrate"], [103.0, 104.0])

    def test_falls_back_to_legacy_altitude_and_derives_distance(self) -> None:
        start = datetime(2026, 7, 16, 5, 47, 49, tzinfo=timezone.utc)
        frames = [
            FakeFitDataMessage(
                "record",
                timestamp=start,
                position_lat=574671527,
                position_long=138146728,
                altitude=525.6,
                heart_rate=83,
            ),
            FakeFitDataMessage(
                "record",
                timestamp=start + timedelta(seconds=1),
                position_lat=574671627,
                position_long=138146828,
                altitude=525.8,
                heart_rate=84,
            ),
        ]

        streams = self._parse_frames(frames)

        self.assertEqual(streams["time"], [0.0, 1.0])
        self.assertEqual(len(streams["distance"]), 2)
        self.assertEqual(streams["distance"][0], 0.0)
        self.assertGreater(streams["distance"][1], 0.0)
        self.assertEqual(streams["altitude"], [525.6, 525.8])
        self.assertEqual(streams["heartrate"], [83.0, 84.0])

    @staticmethod
    def _parse_frames(frames: list[FakeFitDataMessage]):
        import fitdecode

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "activity.fit"
            path.touch()
            FakeFitReader.frames = frames
            with (
                patch.object(fitdecode, "FitDataMessage", FakeFitDataMessage),
                patch.object(fitdecode, "FitReader", FakeFitReader),
            ):
                return parse_activity_file(path)


class FitSummaryTests(unittest.TestCase):
    def test_calculates_cardinal_bounds_and_ignores_invalid_points(self) -> None:
        streams = empty_streams()
        streams["latlng"] = [[50.0, 7.2], [50.3, 7.0], [49.9, 7.4], [float("nan"), 9.0]]

        summary = stream_summary(streams)

        self.assertEqual(summary["bbox_north_lat"], 50.3)
        self.assertEqual(summary["bbox_east_lon"], 7.4)
        self.assertEqual(summary["bbox_south_lat"], 49.9)
        self.assertEqual(summary["bbox_west_lon"], 7.0)

    def test_uses_fit_session_timer_and_record_speeds(self) -> None:
        streams = empty_streams()
        streams.update(
            {
                "_session_distance_m": 10339.0,
                "_session_elapsed_time_s": 3458.0,
                "_session_timer_time_s": 3100.0,
                "_speeds_mps": [0.0, 3.26, 4.01, None],
            }
        )

        summary = stream_summary(streams)

        self.assertEqual(summary["elapsed_time_s"], 3458.0)
        self.assertEqual(summary["moving_time_s"], 3100.0)
        self.assertAlmostEqual(summary["average_speed_mps"], 10339.0 / 3100.0)
        self.assertEqual(summary["max_speed_mps"], 4.01)

    def test_missing_or_zero_timer_does_not_calculate_average_speed(self) -> None:
        for timer in (None, 0.0):
            with self.subTest(timer=timer):
                streams = empty_streams()
                streams.update({"_session_distance_m": 1000.0, "_session_timer_time_s": timer})

                summary = stream_summary(streams)

                self.assertIsNone(summary["average_speed_mps"])

    def test_missing_record_speeds_leaves_max_speed_unset(self) -> None:
        summary = stream_summary(empty_streams())

        self.assertIsNone(summary["max_speed_mps"])


if __name__ == "__main__":
    unittest.main()
