from __future__ import annotations

import csv
import io
import json
import os
import shlex
import sqlite3
import subprocess
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any

from .garmin import create_garmin_client
from .ids import allocate_numeric_id, new_activity_uid
from .streams import activity_file_format, coordinate_summary, parse_activity_file, stream_summary
from .util import file_sha256, haversine_m, iso_to_epoch, parse_bool, parse_float, parse_strava_datetime


STRAVA_COLUMN_MAP = {
    "source_activity_id": 0,
    "start": 1,
    "name": 2,
    "sport_type": 3,
    "description": 4,
    "elapsed_time_s": 15,
    "moving_time_s": 16,
    "distance_m": 17,
    "max_speed_mps": 18,
    "average_speed_mps": 19,
    "total_elevation_gain_m": 20,
    "elev_low_m": 22,
    "elev_high_m": 23,
    "max_cadence": 28,
    "average_cadence": 29,
    "max_heartrate": 30,
    "average_heartrate": 31,
    "average_watts": 33,
    "calories": 34,
    "relative_effort": 37,
    "weighted_average_watts": 46,
    "commute": 50,
    "source_filename": 12,
    "gear_name": 11,
    "bike_id": 68,
    "gear_id": 69,
}


CYCLING_SPORT_TYPES = {
    "ride",
    "mountainbikeride",
    "gravelride",
    "emountainbikeride",
    "virtualride",
    "radfahrt",
    "mountainbike-fahrt",
    "gravel-radfahrt",
    "virtuelle radfahrt",
    "road_biking",
    "gravel_cycling",
    "mountain_biking",
}


def import_strava_export(conn: sqlite3.Connection, export_path: str | Path) -> dict[str, int]:
    export_path = Path(export_path)
    csv_path = export_path / "activities.csv"
    gear_catalog = load_strava_gear_catalog(export_path)
    run_id = start_import(conn, "strava", str(export_path))
    counts = {"inserted": 0, "updated": 0, "skipped": 0, "warnings": 0}
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            header = next(reader)
            for values in reader:
                raw = {f"{idx:03d}:{name}": values[idx] if idx < len(values) else "" for idx, name in enumerate(header)}
                activity = _strava_row_to_activity(values)
                gear_type = resolve_strava_gear_type(
                    values,
                    activity.get("sport_type"),
                    activity.get("gear_name"),
                    gear_catalog,
                )
                source_filename = activity.pop("source_filename") or None
                source_activity_id = str(activity.pop("source_activity_id"))
                source_identity_key = f"strava:{source_activity_id}"
                existing = find_source(conn, source_identity_key)
                file_path = export_path / source_filename if source_filename else None
                file_meta = describe_file(file_path) if file_path and file_path.exists() else None
                file_summary = {}
                if file_meta:
                    file_summary = coordinate_summary_from_file(file_meta["local_path"])
                    if file_summary.pop("_warning", False):
                        counts["warnings"] += 1
                    activity = merge_summary(activity, file_summary)
                if existing:
                    update_activity_gear(conn, existing["activity_uid"], activity.get("gear_id"), activity.get("gear_name"))
                    upsert_gear(conn, activity.get("gear_id"), activity.get("gear_name"), gear_type, raw)
                    update_source(conn, existing["activity_uid"], source_identity_key, file_meta, raw)
                    update_activity_missing_summary(conn, existing["activity_uid"], file_summary)
                    counts["updated"] += 1
                    continue
                activity_uid = find_matching_activity(conn, activity)
                if activity_uid is None:
                    preferred = int(source_activity_id)
                    numeric_id = preferred if not numeric_id_exists(conn, preferred) else allocate_numeric_id(conn)
                    activity_uid = insert_activity(conn, numeric_id, activity)
                    counts["inserted"] += 1
                else:
                    update_activity_gear(conn, activity_uid, activity.get("gear_id"), activity.get("gear_name"))
                    update_activity_missing_summary(conn, activity_uid, file_summary)
                    counts["updated"] += 1
                upsert_gear(conn, activity.get("gear_id"), activity.get("gear_name"), gear_type, raw)
                insert_source(conn, activity_uid, "strava", source_activity_id, source_filename, source_identity_key, file_meta, raw)
                if file_meta:
                    insert_file(conn, activity_uid, "strava", file_meta, original_path=source_filename)
        resolve_activity_gear_names(conn)
        finish_import(conn, run_id, "ok", counts)
        conn.commit()
        return counts
    except Exception as exc:
        finish_import(conn, run_id, "error", counts, str(exc))
        conn.commit()
        raise


def import_file(conn: sqlite3.Connection, path: str | Path, source: str = "file", source_activity_id: str | None = None) -> str:
    path = Path(path)
    file_meta = describe_file(path)
    source_filename = path.name
    source_identity_key = f"{source}:{source_activity_id or source_filename}"
    existing = find_source(conn, source_identity_key)
    if existing:
        update_activity_missing_summary(conn, existing["activity_uid"], activity_from_file(path))
        conn.commit()
        return existing["activity_uid"]
    activity = activity_from_file(path)
    activity_uid = find_matching_activity(conn, activity)
    if activity_uid is None:
        activity_uid = insert_activity(conn, allocate_numeric_id(conn), activity)
    else:
        update_activity_missing_summary(conn, activity_uid, activity)
    insert_source(conn, activity_uid, source, source_activity_id, source_filename, source_identity_key, file_meta, {})
    insert_file(conn, activity_uid, source, file_meta, original_path=str(path))
    conn.commit()
    return activity_uid


def import_zepp(
    conn: sqlite3.Connection,
    source: str,
    inbox: str | Path = "data/inbox/zepp",
    new_only: bool = True,
) -> dict[str, int]:
    inbox_path = Path(inbox)
    inbox_path.mkdir(parents=True, exist_ok=True)
    counts = {"inserted": 0, "updated": 0, "skipped": 0, "warnings": 0}
    if is_remote_source(source) and new_only:
        _import_pending_zepp_files(conn, inbox_path, counts)
        known = {
            row["source_filename"]
            for row in conn.execute(
                "SELECT source_filename FROM activity_sources WHERE source = 'zepp'"
            )
            if row["source_filename"]
        }
        remote_files = list_remote_zepp_files(source)
        new_remote_files = [path for path in remote_files if PurePosixPath(path).name not in known]
        counts["skipped"] += len(remote_files) - len(new_remote_files)
        for remote_path in new_remote_files:
            copy_remote_zepp_file(source, remote_path, inbox_path)
            local_path = inbox_path / PurePosixPath(remote_path).name
            import_file(conn, local_path, source="zepp")
            counts["inserted"] += 1
        return counts
    if is_remote_source(source):
        copy_remote_zepp_source(source, inbox_path)
        source_path = inbox_path
    else:
        source_path = Path(source)
    for path in fit_file_paths(source_path):
        if find_source(conn, f"zepp:{path.name}") is not None:
            counts["skipped"] += 1
            continue
        import_file(conn, path, source="zepp")
        counts["inserted"] += 1
    return counts


def _import_pending_zepp_files(
    conn: sqlite3.Connection,
    inbox_path: Path,
    counts: dict[str, int],
) -> None:
    for path in fit_file_paths(inbox_path):
        if find_source(conn, f"zepp:{path.name}") is None:
            import_file(conn, path, source="zepp")
            counts["inserted"] += 1


def is_remote_source(source: str) -> bool:
    if ":" not in source:
        return False
    if len(source) >= 2 and source[1] == ":" and source[0].isalpha():
        return False
    host, remote_path = source.split(":", 1)
    if not host or not remote_path:
        return False
    return "/" not in host and "\\" not in host


def copy_remote_zepp_source(source: str, inbox_path: Path) -> None:
    remote_source = remote_zepp_fit_source(source)
    command = ["scp", "-p", "-o", "ConnectTimeout=10", remote_source, str(inbox_path)]
    try:
        subprocess.run(command, check=True, timeout=120)
    except FileNotFoundError as exc:
        raise RuntimeError("Zepp import requires scp on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Timed out copying Zepp files from {source}") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Failed to copy Zepp files from {source} with: {' '.join(command)}") from exc


def list_remote_zepp_files(source: str) -> list[str]:
    host, remote_path = source.split(":", 1)
    remote_path_lower = remote_path.lower()
    if remote_path_lower.endswith((".fit", ".fit.gz")) and "*" not in remote_path and "?" not in remote_path:
        return [remote_path]

    posix_path = PurePosixPath(remote_path)
    if "*" in posix_path.name or "?" in posix_path.name:
        directory = str(posix_path.parent)
        patterns = [posix_path.name]
    else:
        directory = remote_path.rstrip("/") or "/"
        patterns = ["*.fit", "*.fit.gz"]

    pattern_expression = " -o ".join(f"-name {shlex.quote(pattern)}" for pattern in patterns)
    remote_command = (
        f"find {shlex.quote(directory)} -maxdepth 1 -type f "
        f"\\( {pattern_expression} \\) -print0"
    )
    command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote_command]
    try:
        completed = subprocess.run(command, check=True, capture_output=True, timeout=30)
    except FileNotFoundError as exc:
        raise RuntimeError("Zepp new-only import requires ssh on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Timed out listing Zepp files from {source}") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip() if exc.stderr else ""
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(f"Failed to list Zepp files from {source}{suffix}") from exc
    return sorted(
        path.decode(errors="surrogateescape")
        for path in completed.stdout.split(b"\0")
        if path
    )


def copy_remote_zepp_file(source: str, remote_path: str, inbox_path: Path) -> None:
    host, _ = source.split(":", 1)
    remote_source = f"{host}:{remote_path}"
    command = ["scp", "-p", "-o", "ConnectTimeout=10", remote_source, str(inbox_path)]
    try:
        subprocess.run(command, check=True, timeout=120)
    except FileNotFoundError as exc:
        raise RuntimeError("Zepp import requires scp on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Timed out copying Zepp file {remote_source}") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Failed to copy Zepp file {remote_source}") from exc


def remote_zepp_fit_source(source: str) -> str:
    host, remote_path = source.split(":", 1)
    remote_path_lower = remote_path.lower()
    if "*" in remote_path or "?" in remote_path or remote_path_lower.endswith((".fit", ".fit.gz")):
        return source
    return f"{host}:{remote_path.rstrip('/')}/*.fit*"


def fit_file_paths(source_path: Path) -> list[Path]:
    if source_path.is_file():
        return [source_path] if is_fit_file(source_path) else []
    if not source_path.exists():
        raise FileNotFoundError(f"Zepp source does not exist: {source_path}")
    return sorted(path for path in source_path.rglob("*") if path.is_file() and is_fit_file(path))


def is_fit_file(path: Path) -> bool:
    return path.name.lower().endswith((".fit", ".fit.gz"))


def sync_garmin(
    conn: sqlite3.Connection,
    limit: int = 100,
    download_dir: str | Path = "data/files/garmin",
    tokenstore: str | None = None,
) -> dict[str, int]:
    client = create_garmin_client(tokenstore)

    from garminconnect import Garmin

    activities = client.get_activities(0, limit)
    if not isinstance(activities, list):
        activities = []
    download_root = Path(download_dir)
    download_root.mkdir(parents=True, exist_ok=True)
    counts = {"inserted": 0, "updated": 0, "skipped": 0, "warnings": 0}
    run_id = start_import(conn, "garmin", str(download_root))
    try:
        for raw in activities:
            activity_id = raw.get("activityId") or raw.get("activity_id")
            if activity_id is None:
                counts["skipped"] += 1
                continue
            source_identity_key = f"garmin:{activity_id}"
            existing = find_source(conn, source_identity_key)
            if existing:
                counts["skipped"] += 1
                continue
            name = safe_filename(raw.get("activityName") or f"garmin-{activity_id}")
            path = download_root / f"{activity_id}_{name}.fit"
            if not path.exists():
                payload = client.download_activity(str(activity_id), dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL)
                path = write_garmin_activity_download(path, payload)
            else:
                path = normalize_garmin_activity_download(path)
            before_sources = conn.execute("SELECT COUNT(*) FROM activity_sources").fetchone()[0]
            activity_uid = import_file(conn, path, source="garmin", source_activity_id=str(activity_id))
            update_activity_from_garmin_raw(conn, activity_uid, raw, path.name)
            update_source(conn, activity_uid, source_identity_key, None, raw)
            after_sources = conn.execute("SELECT COUNT(*) FROM activity_sources").fetchone()[0]
            if after_sources > before_sources:
                counts["inserted"] += 1
            else:
                counts["updated"] += 1
        finish_import(conn, run_id, "ok", counts)
        conn.commit()
        return counts
    except Exception as exc:
        finish_import(conn, run_id, "error", counts, str(exc))
        conn.commit()
        raise


def _strava_row_to_activity(values: list[str]) -> dict[str, Any]:
    def value(name: str) -> str | None:
        idx = STRAVA_COLUMN_MAP[name]
        return values[idx].strip() if idx < len(values) and values[idx].strip() else None

    start_utc, start_local = parse_strava_datetime(value("start"))
    sport_type = normalize_sport_type(value("sport_type"))
    equipment_id = value("gear_id")
    bike_id = value("bike_id") if is_cycling_sport_type(sport_type) else None
    gear_id = normalize_strava_gear_id(equipment_id or bike_id)
    return {
        "source_activity_id": value("source_activity_id"),
        "name": value("name") or "Activity",
        "description": value("description"),
        "sport_type": sport_type,
        "gear_id": gear_id,
        "gear_name": value("gear_name"),
        "commute": int(parse_bool(value("commute"))),
        "start_date_utc": start_utc,
        "start_date_local": start_local,
        "elapsed_time_s": parse_float(value("elapsed_time_s")),
        "moving_time_s": parse_float(value("moving_time_s")),
        "distance_m": parse_float(value("distance_m")),
        "total_elevation_gain_m": parse_float(value("total_elevation_gain_m")),
        "elev_low_m": parse_float(value("elev_low_m")),
        "elev_high_m": parse_float(value("elev_high_m")),
        "average_speed_mps": parse_float(value("average_speed_mps")),
        "max_speed_mps": parse_float(value("max_speed_mps")),
        "average_heartrate": parse_float(value("average_heartrate")),
        "max_heartrate": parse_float(value("max_heartrate")),
        "average_cadence": parse_float(value("average_cadence")),
        "max_cadence": parse_float(value("max_cadence")),
        "average_watts": parse_float(value("average_watts")),
        "weighted_average_watts": parse_float(value("weighted_average_watts")),
        "calories": parse_float(value("calories")),
        "relative_effort": parse_float(value("relative_effort")),
        "source_filename": value("source_filename"),
    }


def load_strava_gear_catalog(export_path: Path) -> dict[str, str]:
    catalog: dict[str, str] = {}
    load_strava_gear_names(export_path / "bikes.csv", "bike", catalog)
    load_strava_gear_names(export_path / "shoes.csv", "shoe", catalog)
    return catalog


def load_strava_gear_names(path: Path, gear_type: str, catalog: dict[str, str]) -> None:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        for row in reader:
            name = strava_gear_catalog_name(row)
            if name:
                catalog[name] = gear_type


def strava_gear_catalog_name(row: dict[str, str]) -> str | None:
    explicit_name = (row.get("Fahrradname") or row.get("Schuhname") or "").strip()
    if explicit_name:
        return explicit_name
    brand = (row.get("Fahrradmarke") or row.get("Schuhmarke") or "").strip()
    model = (row.get("Fahrradmodell") or row.get("Schuhmodell") or "").strip()
    return " ".join(part for part in (brand, model) if part) or None


def resolve_strava_gear_type(
    values: list[str],
    sport_type: str | None,
    gear_name: str | None,
    catalog: dict[str, str],
) -> str | None:
    bike_id = value_at(values, STRAVA_COLUMN_MAP["bike_id"])
    gear_id = value_at(values, STRAVA_COLUMN_MAP["gear_id"])
    if gear_id:
        return "shoe"
    if bike_id and is_cycling_sport_type(sport_type):
        return "bike"
    if gear_name:
        return catalog.get(gear_name)
    return None


def is_cycling_sport_type(sport_type: str | None) -> bool:
    return (sport_type or "").strip().lower() in CYCLING_SPORT_TYPES


def value_at(values: list[str], idx: int) -> str | None:
    return values[idx].strip() if idx < len(values) and values[idx].strip() else None


def normalize_strava_gear_id(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value.endswith(".0") and value[:-2].isdigit():
        return value[:-2]
    return value or None


def activity_from_file(path: str | Path) -> dict[str, Any]:
    streams = parse_activity_file(path)
    summary = stream_summary(streams)
    file_format, _compression = activity_file_format(path)
    name = Path(path).stem
    if name.endswith(".fit") or name.endswith(".tcx") or name.endswith(".gpx"):
        name = Path(name).stem
    return {
        "name": name,
        "description": None,
        "sport_type": file_format.upper() if file_format else "Activity",
        "start_date_utc": None,
        "start_date_local": None,
        "moving_time_s": summary.get("elapsed_time_s"),
        **summary,
    }


def merge_missing_summary(activity: dict[str, Any], path: str | Path) -> dict[str, Any]:
    try:
        summary = stream_summary(parse_activity_file(path))
    except Exception:
        return activity
    return merge_summary(activity, summary)


def update_activity_from_garmin_raw(conn: sqlite3.Connection, activity_uid: str, raw: dict[str, Any], source_filename: str | None = None) -> None:
    activity = garmin_raw_to_activity(raw)
    if not activity:
        return
    current_name = Path(source_filename).stem if source_filename else None
    conn.execute(
        """
        UPDATE activities
        SET name = CASE
                WHEN ? IS NOT NULL AND name = ? THEN COALESCE(?, name)
                ELSE name
            END,
            sport_type = COALESCE(?, sport_type),
            private = COALESCE(?, private),
            visibility = COALESCE(visibility, ?),
            start_date_utc = COALESCE(start_date_utc, ?),
            start_date_local = COALESCE(start_date_local, ?),
            timezone = COALESCE(timezone, ?),
            elapsed_time_s = COALESCE(elapsed_time_s, ?),
            moving_time_s = COALESCE(moving_time_s, ?),
            distance_m = COALESCE(distance_m, ?),
            total_elevation_gain_m = COALESCE(total_elevation_gain_m, ?),
            elev_low_m = COALESCE(elev_low_m, ?),
            elev_high_m = COALESCE(elev_high_m, ?),
            average_speed_mps = COALESCE(average_speed_mps, ?),
            max_speed_mps = COALESCE(max_speed_mps, ?),
            average_heartrate = COALESCE(average_heartrate, ?),
            max_heartrate = COALESCE(max_heartrate, ?),
            calories = COALESCE(calories, ?),
            start_lat = COALESCE(start_lat, ?),
            start_lon = COALESCE(start_lon, ?),
            end_lat = COALESCE(end_lat, ?),
            end_lon = COALESCE(end_lon, ?),
            updated_at = CURRENT_TIMESTAMP
        WHERE activity_uid = ?
        """,
        (
            current_name,
            current_name,
            activity.get("name"),
            activity.get("sport_type"),
            activity.get("private"),
            activity.get("visibility"),
            activity.get("start_date_utc"),
            activity.get("start_date_local"),
            activity.get("timezone"),
            activity.get("elapsed_time_s"),
            activity.get("moving_time_s"),
            activity.get("distance_m"),
            activity.get("total_elevation_gain_m"),
            activity.get("elev_low_m"),
            activity.get("elev_high_m"),
            activity.get("average_speed_mps"),
            activity.get("max_speed_mps"),
            activity.get("average_heartrate"),
            activity.get("max_heartrate"),
            activity.get("calories"),
            activity.get("start_lat"),
            activity.get("start_lon"),
            activity.get("end_lat"),
            activity.get("end_lon"),
            activity_uid,
        ),
    )


def garmin_raw_to_activity(raw: dict[str, Any]) -> dict[str, Any]:
    activity_type = raw.get("activityType") if isinstance(raw.get("activityType"), dict) else {}
    privacy = raw.get("privacy") if isinstance(raw.get("privacy"), dict) else {}
    visibility = privacy.get("typeKey")
    return {
        "name": raw.get("activityName"),
        "sport_type": normalize_sport_type(activity_type.get("typeKey")),
        "private": int(visibility == "private") if visibility else None,
        "visibility": visibility,
        "start_date_utc": garmin_datetime(raw.get("startTimeGMT"), utc=True),
        "start_date_local": garmin_datetime(raw.get("startTimeLocal")),
        "timezone": raw.get("timeZoneUnitDTO", {}).get("unitKey") if isinstance(raw.get("timeZoneUnitDTO"), dict) else None,
        "elapsed_time_s": parse_float(raw.get("elapsedDuration") or raw.get("duration")),
        "moving_time_s": parse_float(raw.get("movingDuration")),
        "distance_m": parse_float(raw.get("distance")),
        "total_elevation_gain_m": parse_float(raw.get("elevationGain")),
        "elev_low_m": parse_float(raw.get("minElevation")),
        "elev_high_m": parse_float(raw.get("maxElevation")),
        "average_speed_mps": parse_float(raw.get("averageSpeed")),
        "max_speed_mps": parse_float(raw.get("maxSpeed")),
        "average_heartrate": parse_float(raw.get("averageHR")),
        "max_heartrate": parse_float(raw.get("maxHR")),
        "calories": parse_float(raw.get("calories")),
        "start_lat": parse_float(raw.get("startLatitude")),
        "start_lon": parse_float(raw.get("startLongitude")),
        "end_lat": parse_float(raw.get("endLatitude")),
        "end_lon": parse_float(raw.get("endLongitude")),
    }


def garmin_datetime(value: Any, utc: bool = False) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if utc:
        parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        return parsed.isoformat().replace("+00:00", "Z")
    return parsed.isoformat()


def write_garmin_activity_download(path: str | Path, payload: bytes) -> Path:
    path = Path(path)
    extracted = extract_garmin_activity_payload(path, payload)
    if extracted is not None:
        return extracted
    path.write_bytes(payload)
    return path


def normalize_garmin_activity_download(path: str | Path) -> Path:
    path = Path(path)
    if not zipfile.is_zipfile(path):
        return path
    with path.open("rb") as file:
        extracted = extract_garmin_activity_payload(path, file.read())
    return extracted or path


def extract_garmin_activity_payload(path: Path, payload: bytes) -> Path | None:
    if not payload.startswith(b"PK"):
        return None
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        member = first_activity_archive_member(archive)
        if member is None:
            return None
        suffix = Path(member).suffix.lower() or path.suffix
        target = path.with_suffix(suffix)
        target.write_bytes(archive.read(member))
    return target


def first_activity_archive_member(archive: zipfile.ZipFile) -> str | None:
    for member in archive.namelist():
        if Path(member).suffix.lower() in {".fit", ".tcx", ".gpx"}:
            return member
    return None


def scalar_summary_from_file(path: str | Path) -> dict[str, Any]:
    try:
        return stream_summary(parse_activity_file(path))
    except Exception:
        return {"_warning": True}


def coordinate_summary_from_file(path: str | Path) -> dict[str, Any]:
    try:
        return coordinate_summary(path)
    except Exception:
        return {"_warning": True}


def merge_summary(activity: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    merged = dict(activity)
    for key, value in summary.items():
        if key.startswith("_"):
            continue
        if merged.get(key) is None and value is not None:
            merged[key] = value
    return merged


def update_activity_missing_summary(conn: sqlite3.Connection, activity_uid: str, summary: dict[str, Any]) -> None:
    update_activity_bounds(conn, activity_uid, summary)
    allowed = {
        "sport_type",
        "start_date_utc",
        "start_date_local",
        "timezone",
        "elapsed_time_s",
        "moving_time_s",
        "distance_m",
        "total_elevation_gain_m",
        "elev_low_m",
        "elev_high_m",
        "average_speed_mps",
        "max_speed_mps",
        "average_heartrate",
        "max_heartrate",
        "average_cadence",
        "max_cadence",
        "average_watts",
        "start_lat",
        "start_lon",
        "end_lat",
        "end_lon",
    }
    values = {key: value for key, value in summary.items() if key in allowed and value is not None}
    if not values:
        return
    assignments = []
    for key in values:
        if key == "sport_type":
            assignments.append("sport_type = CASE WHEN sport_type IS NULL OR sport_type = 'FIT' THEN COALESCE(?, sport_type) ELSE sport_type END")
        else:
            assignments.append(f"{key} = COALESCE({key}, ?)")
    conn.execute(
        f"UPDATE activities SET {', '.join(assignments)}, updated_at = CURRENT_TIMESTAMP WHERE activity_uid = ?",
        [*values.values(), activity_uid],
    )


def update_activity_bounds(conn: sqlite3.Connection, activity_uid: str, summary: dict[str, Any]) -> None:
    keys = ("bbox_north_lat", "bbox_east_lon", "bbox_south_lat", "bbox_west_lon")
    incoming = {key: summary.get(key) for key in keys}
    if not any(value is not None for value in incoming.values()):
        return
    row = conn.execute(
        f"SELECT {', '.join(keys)} FROM activities WHERE activity_uid = ?",
        (activity_uid,),
    ).fetchone()
    if row is None:
        return
    values = {
        "bbox_north_lat": _outer_bound(row["bbox_north_lat"], incoming["bbox_north_lat"], max),
        "bbox_east_lon": _outer_bound(row["bbox_east_lon"], incoming["bbox_east_lon"], max),
        "bbox_south_lat": _outer_bound(row["bbox_south_lat"], incoming["bbox_south_lat"], min),
        "bbox_west_lon": _outer_bound(row["bbox_west_lon"], incoming["bbox_west_lon"], min),
    }
    conn.execute(
        """
        UPDATE activities
        SET bbox_north_lat = ?, bbox_east_lon = ?, bbox_south_lat = ?, bbox_west_lon = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE activity_uid = ?
        """,
        (*values.values(), activity_uid),
    )


def _outer_bound(current: Any, incoming: Any, choose) -> Any:
    if current is None:
        return incoming
    if incoming is None:
        return current
    return choose(float(current), float(incoming))


def backfill_activity_bounds(conn: sqlite3.Connection, workers: int | None = None) -> dict[str, int]:
    counts = {"updated": 0, "without_coordinates": 0, "missing_files": 0, "unreadable_files": 0}
    files = conn.execute(
        "SELECT activity_uid, local_path FROM activity_files ORDER BY activity_uid, id"
    ).fetchall()
    activity_uids = {row["activity_uid"] for row in files}
    tasks = [(row["activity_uid"], row["local_path"]) for row in files]
    workers = workers if workers is not None else min(os.cpu_count() or 1, 8)
    if workers <= 1:
        results = map(_read_file_bounds, tasks)
    else:
        executor = ProcessPoolExecutor(max_workers=workers)
        results = executor.map(_read_file_bounds, tasks, chunksize=10)
    bounds_by_activity: dict[str, dict[str, float]] = {}
    try:
        for activity_uid, status, summary in results:
            if status == "missing":
                counts["missing_files"] += 1
                continue
            if status == "unreadable":
                counts["unreadable_files"] += 1
                continue
            if not summary:
                continue
            bounds = bounds_by_activity.setdefault(activity_uid, {})
            bounds["bbox_north_lat"] = max(bounds.get("bbox_north_lat", float("-inf")), summary["bbox_north_lat"])
            bounds["bbox_east_lon"] = max(bounds.get("bbox_east_lon", float("-inf")), summary["bbox_east_lon"])
            bounds["bbox_south_lat"] = min(bounds.get("bbox_south_lat", float("inf")), summary["bbox_south_lat"])
            bounds["bbox_west_lon"] = min(bounds.get("bbox_west_lon", float("inf")), summary["bbox_west_lon"])
    finally:
        if workers > 1:
            executor.shutdown()
    counts["without_coordinates"] = len(activity_uids - bounds_by_activity.keys())
    for activity_uid, bounds in bounds_by_activity.items():
        if not bounds:
            continue
        conn.execute(
            """
            UPDATE activities
            SET bbox_north_lat = ?, bbox_east_lon = ?, bbox_south_lat = ?, bbox_west_lon = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE activity_uid = ?
            """,
            (
                bounds["bbox_north_lat"],
                bounds["bbox_east_lon"],
                bounds["bbox_south_lat"],
                bounds["bbox_west_lon"],
                activity_uid,
            ),
        )
        counts["updated"] += 1
    return counts


def _read_file_bounds(task: tuple[str, str]) -> tuple[str, str, dict[str, float]]:
    activity_uid, local_path = task
    path = Path(local_path)
    if not path.exists():
        return activity_uid, "missing", {}
    try:
        summary = stream_summary(parse_activity_file(path))
    except Exception:
        return activity_uid, "unreadable", {}
    keys = ("bbox_north_lat", "bbox_east_lon", "bbox_south_lat", "bbox_west_lon")
    if summary.get("bbox_north_lat") is None:
        return activity_uid, "without_coordinates", {}
    return activity_uid, "ok", {key: float(summary[key]) for key in keys}


def update_activity_gear(conn: sqlite3.Connection, activity_uid: str, gear_id: Any, gear_name: Any) -> None:
    if gear_id is None and gear_name is None:
        conn.execute(
            """
            UPDATE activities
            SET gear_id = NULL, gear_name = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE activity_uid = ?
              AND (gear_id IS NOT NULL OR gear_name IS NOT NULL)
            """,
            (activity_uid,),
        )
        return
    conn.execute(
        """
        UPDATE activities
        SET gear_id = ?, gear_name = COALESCE(?, gear_name), updated_at = CURRENT_TIMESTAMP
        WHERE activity_uid = ?
          AND (gear_id IS NOT ? OR (? IS NOT NULL AND gear_name IS NOT ?))
        """,
        (gear_id, gear_name, activity_uid, gear_id, gear_name, gear_name),
    )


def cleanup_backcountry_gear(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT activities.activity_uid, activities.sport_type
        FROM activities
        JOIN gear ON gear.id = activities.gear_id
        WHERE lower(COALESCE(gear.type, '')) = 'bike'
        """
    ).fetchall()
    non_cycling_uids = [
        row["activity_uid"]
        for row in rows
        if not is_cycling_sport_type(normalize_sport_type(row["sport_type"]))
    ]
    if not non_cycling_uids:
        return 0
    placeholders = ",".join("?" for _ in non_cycling_uids)
    cursor = conn.execute(
        f"""
        UPDATE activities
        SET gear_id = NULL, gear_name = NULL, updated_at = CURRENT_TIMESTAMP
        WHERE activity_uid IN ({placeholders})
        """,
        non_cycling_uids,
    )
    return cursor.rowcount


def upsert_gear(conn: sqlite3.Connection, gear_id: Any, gear_name: Any, gear_type: str | None, raw_payload: dict[str, Any] | None = None) -> None:
    if not gear_id:
        return
    name = str(gear_name or gear_id).strip() or str(gear_id)
    conn.execute(
        """
        INSERT INTO gear (id, name, type, source, raw_payload_json, updated_at)
        VALUES (?, ?, ?, 'strava', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            type = COALESCE(excluded.type, gear.type),
            source = COALESCE(excluded.source, gear.source),
            raw_payload_json = excluded.raw_payload_json,
            updated_at = CURRENT_TIMESTAMP
        """,
        (str(gear_id), name, gear_type, json.dumps(raw_payload or {}, ensure_ascii=False, sort_keys=True)),
    )


def resolve_activity_gear_names(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        UPDATE activities
        SET gear_name = (
                SELECT gear.name
                FROM gear
                WHERE gear.id = activities.gear_id
            ),
            updated_at = CURRENT_TIMESTAMP
        WHERE gear_id IS NOT NULL
          AND gear_name IS NULL
          AND EXISTS (
                SELECT 1
                FROM gear
                WHERE gear.id = activities.gear_id
            )
        """
    )


def describe_file(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    file_format, compression = activity_file_format(path)
    stat = path.stat()
    return {
        "local_path": str(path),
        "file_format": file_format,
        "compression": compression,
        "file_sha256": file_sha256(path),
        "size_bytes": stat.st_size,
        "mtime": stat.st_mtime,
    }


def find_source(conn: sqlite3.Connection, source_identity_key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM activity_sources WHERE source_identity_key = ?",
        (source_identity_key,),
    ).fetchone()


def numeric_id_exists(conn: sqlite3.Connection, numeric_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM activities WHERE numeric_id = ?",
        (numeric_id,),
    ).fetchone() is not None


def find_matching_activity(conn: sqlite3.Connection, activity: dict[str, Any]) -> str | None:
    start_epoch = iso_to_epoch(activity.get("start_date_utc")) or iso_to_epoch(activity.get("start_date_local"))
    distance = activity.get("distance_m")
    sport_type = canonical_sport_type(activity.get("sport_type"))
    if start_epoch is None or distance is None or not sport_type:
        return None
    rows = conn.execute(
        """
        SELECT activity_uid, start_date_utc, start_date_local, distance_m, sport_type, start_lat, start_lon
        FROM activities
        WHERE sport_type IS NOT NULL
        """,
    ).fetchall()
    for row in rows:
        other_epoch = iso_to_epoch(row["start_date_utc"]) or iso_to_epoch(row["start_date_local"])
        if other_epoch is None or abs(other_epoch - start_epoch) > 180:
            continue
        other_distance = row["distance_m"]
        if other_distance is None or abs(float(other_distance) - float(distance)) > max(250.0, float(distance) * 0.01):
            continue
        if canonical_sport_type(row["sport_type"]) != sport_type:
            continue
        if activity.get("start_lat") is not None and row["start_lat"] is not None:
            start_gap = haversine_m(float(activity["start_lat"]), float(activity["start_lon"]), float(row["start_lat"]), float(row["start_lon"]))
            if start_gap > 500:
                continue
        return row["activity_uid"]
    return None


def insert_activity(conn: sqlite3.Connection, numeric_id: int, activity: dict[str, Any]) -> str:
    activity_uid = new_activity_uid()
    activity = dict(activity)
    activity["name"] = activity.get("name") or "Activity"
    activity["commute"] = int(bool(activity.get("commute")))
    activity["private"] = int(bool(activity.get("private")))
    columns = [
        "activity_uid",
        "numeric_id",
        "name",
        "description",
        "sport_type",
        "gear_id",
        "gear_name",
        "commute",
        "private",
        "visibility",
        "start_date_utc",
        "start_date_local",
        "timezone",
        "elapsed_time_s",
        "moving_time_s",
        "distance_m",
        "total_elevation_gain_m",
        "elev_low_m",
        "elev_high_m",
        "average_speed_mps",
        "max_speed_mps",
        "average_heartrate",
        "max_heartrate",
        "average_cadence",
        "max_cadence",
        "average_watts",
        "weighted_average_watts",
        "calories",
        "relative_effort",
        "suffer_score",
        "start_lat",
        "start_lon",
        "end_lat",
        "end_lon",
        "bbox_north_lat",
        "bbox_east_lon",
        "bbox_south_lat",
        "bbox_west_lon",
    ]
    row = {"activity_uid": activity_uid, "numeric_id": numeric_id, **activity}
    placeholders = ", ".join("?" for _ in columns)
    conn.execute(
        f"INSERT INTO activities ({', '.join(columns)}) VALUES ({placeholders})",
        [row.get(column) for column in columns],
    )
    return activity_uid


def insert_source(
    conn: sqlite3.Connection,
    activity_uid: str,
    source: str,
    source_activity_id: str | None,
    source_filename: str | None,
    source_identity_key: str,
    file_meta: dict[str, Any] | None,
    raw_payload: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO activity_sources (
            activity_uid, source, source_activity_id, source_filename, file_sha256,
            source_identity_key, raw_payload_json, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (
            activity_uid,
            source,
            source_activity_id,
            source_filename,
            file_meta.get("file_sha256") if file_meta else None,
            source_identity_key,
            json.dumps(raw_payload, ensure_ascii=False, sort_keys=True),
        ),
    )


def update_source(conn: sqlite3.Connection, activity_uid: str, source_identity_key: str, file_meta: dict[str, Any] | None, raw_payload: dict[str, Any]) -> None:
    conn.execute(
        """
        UPDATE activity_sources
        SET file_sha256 = COALESCE(?, file_sha256),
            raw_payload_json = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE source_identity_key = ?
        """,
        (
            file_meta.get("file_sha256") if file_meta else None,
            json.dumps(raw_payload, ensure_ascii=False, sort_keys=True),
            source_identity_key,
        ),
    )
    if file_meta:
        insert_file(conn, activity_uid, "strava", file_meta, original_path=file_meta["local_path"])


def insert_file(conn: sqlite3.Connection, activity_uid: str, source: str, file_meta: dict[str, Any], original_path: str | None) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO activity_files (
            activity_uid, source, local_path, original_path, file_format, compression,
            file_sha256, size_bytes, mtime, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (
            activity_uid,
            source,
            file_meta["local_path"],
            original_path,
            file_meta["file_format"],
            file_meta["compression"],
            file_meta["file_sha256"],
            file_meta["size_bytes"],
            file_meta["mtime"],
        ),
    )


def start_import(conn: sqlite3.Connection, source: str, source_path: str) -> int:
    cursor = conn.execute(
        "INSERT INTO imports (source, source_path) VALUES (?, ?)",
        (source, source_path),
    )
    return int(cursor.lastrowid)


def finish_import(conn: sqlite3.Connection, run_id: int, status: str, counts: dict[str, int], error: str | None = None) -> None:
    conn.execute(
        """
        UPDATE imports
        SET finished_at = CURRENT_TIMESTAMP,
            status = ?,
            inserted_count = ?,
            updated_count = ?,
            skipped_count = ?,
            warning_count = ?,
            error = ?
        WHERE id = ?
        """,
        (
            status,
            counts.get("inserted", 0),
            counts.get("updated", 0),
            counts.get("skipped", 0),
            counts.get("warnings", 0),
            error,
            run_id,
        ),
    )


def normalize_sport_type(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    mapping = {
        "Radfahrt": "Ride",
        "Spaziergang": "Walk",
        "Lauf": "Run",
        "Laufen": "Run",
        "Wanderung": "Hike",
        "Mountainbike-Fahrt": "MountainBikeRide",
        "Gravel-Radfahrt": "GravelRide",
        "cycling": "Ride",
        "gravel_cycling": "GravelRide",
        "hiking": "Hike",
        "mountain_biking": "MountainBikeRide",
        "running": "Run",
        "swimming": "Swim",
        "walking": "Walk",
    }
    return mapping.get(text, mapping.get(text.lower(), text))


def canonical_sport_type(value: Any) -> str:
    normalized = normalize_sport_type(str(value).strip()) if value is not None else None
    return (normalized or "").lower()


def safe_filename(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in value.strip())
    return cleaned[:120] or "activity"
