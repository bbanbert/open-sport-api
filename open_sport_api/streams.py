from __future__ import annotations

import gzip
import math
import warnings
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .util import cumulative_distance, open_maybe_gzip, parse_float


STREAM_KEYS = ("latlng", "time", "distance", "altitude", "heartrate", "cadence", "watts")


def activity_file_format(path: str | Path) -> tuple[str, str | None]:
    path = Path(path)
    suffixes = [suffix.lower().lstrip(".") for suffix in path.suffixes]
    compression = "gz" if suffixes and suffixes[-1] == "gz" else None
    if compression:
        suffixes = suffixes[:-1]
    file_format = suffixes[-1] if suffixes else ""
    return file_format, compression


def parse_activity_file(path: str | Path) -> dict[str, list[Any]]:
    file_format, _compression = activity_file_format(path)
    if file_format == "gpx":
        return parse_gpx(path)
    if file_format == "tcx":
        return parse_tcx(path)
    if file_format == "fit":
        return parse_fit(path)
    return empty_streams()


def coordinate_summary(path: str | Path) -> dict[str, Any]:
    file_format, _compression = activity_file_format(path)
    if file_format not in {"fit", "gpx", "tcx"}:
        return {}
    summary = stream_summary(parse_activity_file(path))
    return {
        key: summary[key]
        for key in (
            "start_lat",
            "start_lon",
            "end_lat",
            "end_lon",
            "bbox_north_lat",
            "bbox_east_lon",
            "bbox_south_lat",
            "bbox_west_lon",
        )
        if summary.get(key) is not None
    }


def empty_streams() -> dict[str, list[Any]]:
    return {key: [] for key in STREAM_KEYS}


def _elapsed_seconds(times: list[str | None]) -> list[float]:
    parsed_times = []
    first = None
    for value in times:
        if not value:
            parsed_times.append(None)
            continue
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed_times.append(None)
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if first is None:
            first = dt
        parsed_times.append(dt)
    if first is None:
        return []
    return [float((dt - first).total_seconds()) if dt is not None else None for dt in parsed_times]


def parse_gpx(path: str | Path) -> dict[str, list[Any]]:
    streams = empty_streams()
    root = parse_xml_activity_file(path)
    points = []
    altitudes = []
    times = []
    for element in root.iter():
        if not element.tag.endswith("trkpt"):
            continue
        lat = parse_float(element.attrib.get("lat"))
        lon = parse_float(element.attrib.get("lon"))
        if lat is None or lon is None:
            continue
        points.append([lat, lon])
        altitude = None
        time_value = None
        for child in element:
            if child.tag.endswith("ele"):
                altitude = parse_float(child.text)
            elif child.tag.endswith("time"):
                time_value = (child.text or "").strip() or None
        altitudes.append(altitude)
        times.append(time_value)
    streams["latlng"] = points
    streams["altitude"] = altitudes
    streams["time"] = _elapsed_seconds(times)
    streams["distance"] = cumulative_distance(points)
    return streams


def parse_tcx(path: str | Path) -> dict[str, list[Any]]:
    streams = empty_streams()
    root = parse_xml_activity_file(path)
    points = []
    altitudes = []
    distances = []
    heartrates = []
    cadences = []
    times = []
    for trackpoint in root.iter():
        if not trackpoint.tag.endswith("Trackpoint"):
            continue
        lat = lon = altitude = distance = heartrate = cadence = None
        time_value = None
        for child in trackpoint.iter():
            tag = child.tag.rsplit("}", 1)[-1]
            text = (child.text or "").strip()
            if tag == "Time":
                time_value = text or None
            elif tag == "LatitudeDegrees":
                lat = parse_float(text)
            elif tag == "LongitudeDegrees":
                lon = parse_float(text)
            elif tag == "AltitudeMeters":
                altitude = parse_float(text)
            elif tag == "DistanceMeters":
                distance = parse_float(text)
            elif tag == "Value":
                heartrate = heartrate if heartrate is not None else parse_float(text)
            elif tag == "Cadence":
                cadence = parse_float(text)
        if lat is None or lon is None:
            continue
        points.append([lat, lon])
        altitudes.append(altitude)
        distances.append(distance)
        heartrates.append(heartrate)
        cadences.append(cadence)
        times.append(time_value)
    streams["latlng"] = points
    streams["altitude"] = altitudes
    streams["distance"] = distances if any(value is not None for value in distances) else cumulative_distance(points)
    streams["heartrate"] = heartrates
    streams["cadence"] = cadences
    streams["time"] = _elapsed_seconds(times)
    return streams


def parse_xml_activity_file(path: str | Path) -> ET.Element:
    with open_maybe_gzip(path, "rt") as file:
        text = file.read()
    return ET.fromstring(text.lstrip("\ufeff \t\r\n"))


def parse_fit(path: str | Path) -> dict[str, list[Any]]:
    try:
        import fitdecode
    except ImportError as exc:
        raise RuntimeError("FIT parsing requires the fitdecode package") from exc

    streams = empty_streams()
    points = []
    timestamps = []
    speeds = []
    first_timestamp = None
    sport_type = None
    session_distance = None
    session_elapsed_time = None
    session_timer_time = None
    with _fit_binary_file(path) as file:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with fitdecode.FitReader(file) as reader:
                for frame in reader:
                    if not isinstance(frame, fitdecode.FitDataMessage):
                        continue
                    if frame.name == "session":
                        values = {field.name: field.value for field in frame.fields}
                        sport_type = fit_sport_type(values.get("sport")) or sport_type
                        session_distance = _finite_float(values.get("total_distance"))
                        session_elapsed_time = _finite_float(values.get("total_elapsed_time"))
                        session_timer_time = _finite_float(values.get("total_timer_time"))
                        start_time = values.get("start_time")
                        if isinstance(start_time, datetime) and first_timestamp is None:
                            if start_time.tzinfo is None:
                                start_time = start_time.replace(tzinfo=timezone.utc)
                            first_timestamp = start_time
                        continue
                    if frame.name != "record":
                        continue
                    values = {field.name: field.value for field in frame.fields}
                    speed = _finite_float(values.get("enhanced_speed"))
                    if speed is None:
                        speed = _finite_float(values.get("speed"))
                    if speed is not None:
                        speeds.append(speed)
                    lat = _semicircle_to_degrees(values.get("position_lat"))
                    lon = _semicircle_to_degrees(values.get("position_long"))
                    if lat is not None and lon is not None:
                        points.append([lat, lon])
                    timestamp = values.get("timestamp")
                    elapsed_time = None
                    if isinstance(timestamp, datetime):
                        if timestamp.tzinfo is None:
                            timestamp = timestamp.replace(tzinfo=timezone.utc)
                        if first_timestamp is None:
                            first_timestamp = timestamp
                        elapsed_time = float((timestamp - first_timestamp).total_seconds())
                    timestamps.append(elapsed_time)
                    altitude = _finite_float(values.get("enhanced_altitude"))
                    if altitude is None:
                        altitude = _finite_float(values.get("altitude"))
                    streams["altitude"].append(altitude)
                    streams["distance"].append(_finite_float(values.get("distance")))
                    streams["heartrate"].append(_finite_float(values.get("heart_rate")))
                    streams["cadence"].append(_finite_float(values.get("cadence")))
                    streams["watts"].append(_finite_float(values.get("power")))
    streams["latlng"] = points
    streams["time"] = timestamps
    if first_timestamp is not None:
        streams["_start_date_utc"] = first_timestamp.isoformat().replace("+00:00", "Z")
    if sport_type is not None:
        streams["_sport_type"] = sport_type
    if session_distance is not None:
        streams["_session_distance_m"] = session_distance
    if session_elapsed_time is not None:
        streams["_session_elapsed_time_s"] = session_elapsed_time
    if session_timer_time is not None:
        streams["_session_timer_time_s"] = session_timer_time
    streams["_speeds_mps"] = speeds
    if not any(value is not None for value in streams["distance"]):
        streams["distance"] = cumulative_distance(points)
    return streams


def first_fit_point(path: str | Path) -> list[float] | None:
    try:
        import fitdecode
    except ImportError as exc:
        raise RuntimeError("FIT parsing requires the fitdecode package") from exc

    with _fit_binary_file(path) as file:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with fitdecode.FitReader(file) as reader:
                for frame in reader:
                    if not isinstance(frame, fitdecode.FitDataMessage):
                        continue
                    if frame.name != "record":
                        continue
                    values = {field.name: field.value for field in frame.fields}
                    lat = _semicircle_to_degrees(values.get("position_lat"))
                    lon = _semicircle_to_degrees(values.get("position_long"))
                    if lat is not None and lon is not None:
                        return [lat, lon]
    return None


def _fit_binary_file(path: str | Path):
    path = Path(path)
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rb")
    return path.open("rb")


def _semicircle_to_degrees(value: Any) -> float | None:
    number = _finite_float(value)
    if number is None:
        return None
    return number * (180.0 / 2**31)


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def stream_summary(streams: dict[str, list[Any]]) -> dict[str, Any]:
    points = streams.get("latlng") or []
    valid_points = []
    for point in points:
        if len(point) < 2:
            continue
        lat = _finite_float(point[0])
        lon = _finite_float(point[1])
        if lat is not None and lon is not None:
            valid_points.append([lat, lon])
    latitudes = [point[0] for point in valid_points]
    longitudes = [point[1] for point in valid_points]
    altitudes = [float(value) for value in streams.get("altitude") or [] if value is not None]
    distances = [float(value) for value in streams.get("distance") or [] if value is not None]
    times = [float(value) for value in streams.get("time") or [] if value is not None]
    heartrates = [float(value) for value in streams.get("heartrate") or [] if value is not None]
    cadences = [float(value) for value in streams.get("cadence") or [] if value is not None]
    watts = [float(value) for value in streams.get("watts") or [] if value is not None]
    speeds = [float(value) for value in streams.get("_speeds_mps") or [] if value is not None]
    session_distance = _finite_float(streams.get("_session_distance_m"))
    session_elapsed_time = _finite_float(streams.get("_session_elapsed_time_s"))
    session_timer_time = _finite_float(streams.get("_session_timer_time_s"))
    average_speed = None
    if session_distance is not None and session_timer_time is not None and session_timer_time > 0:
        average_speed = session_distance / session_timer_time
    elevation_gain = 0.0
    previous = None
    for altitude in altitudes:
        if previous is not None and altitude > previous:
            elevation_gain += altitude - previous
        previous = altitude
    return {
        "distance_m": distances[-1] if distances else session_distance,
        "elapsed_time_s": session_elapsed_time if session_elapsed_time is not None else (times[-1] if times else None),
        "moving_time_s": session_timer_time,
        "average_speed_mps": average_speed,
        "max_speed_mps": max(speeds) if speeds else None,
        "total_elevation_gain_m": elevation_gain if elevation_gain else None,
        "elev_low_m": min(altitudes) if altitudes else None,
        "elev_high_m": max(altitudes) if altitudes else None,
        "average_heartrate": sum(heartrates) / len(heartrates) if heartrates else None,
        "max_heartrate": max(heartrates) if heartrates else None,
        "average_cadence": sum(cadences) / len(cadences) if cadences else None,
        "max_cadence": max(cadences) if cadences else None,
        "average_watts": sum(watts) / len(watts) if watts else None,
        "sport_type": streams.get("_sport_type"),
        "start_date_utc": streams.get("_start_date_utc"),
        "start_lat": valid_points[0][0] if valid_points else None,
        "start_lon": valid_points[0][1] if valid_points else None,
        "end_lat": valid_points[-1][0] if valid_points else None,
        "end_lon": valid_points[-1][1] if valid_points else None,
        "bbox_north_lat": max(latitudes) if latitudes else None,
        "bbox_east_lon": max(longitudes) if longitudes else None,
        "bbox_south_lat": min(latitudes) if latitudes else None,
        "bbox_west_lon": min(longitudes) if longitudes else None,
    }


def fit_sport_type(value: Any) -> str | None:
    if value is None:
        return None
    mapping = {
        "cycling": "Ride",
        "generic": "Activity",
        "hiking": "Hike",
        "running": "Run",
        "swimming": "Swim",
        "walking": "Walk",
    }
    text = str(value).strip().lower()
    return mapping.get(text, str(value).strip() or None)
