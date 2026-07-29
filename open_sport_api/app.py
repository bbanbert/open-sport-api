from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, request
from werkzeug.routing import BaseConverter

from .db import DEFAULT_DB_PATH, connect, init_db, row_to_dict
from .garmin import GarminUpdateError, create_garmin_client, update_garmin_activity
from .polyline import encode_polyline
from .streams import STREAM_KEYS, parse_activity_file
from .util import iso_to_epoch


def create_app(db_path: str | Path | None = None) -> Flask:
    app = Flask(__name__)
    app.url_map.converters["signed_int"] = SignedIntConverter
    app.config["OPEN_SPORT_DB"] = str(db_path or os.getenv("OPEN_SPORT_DB", DEFAULT_DB_PATH))
    app.config["GARMIN_CLIENT_FACTORY"] = create_garmin_client

    @app.after_request
    def add_cors_headers(response: Response) -> Response:
        response.headers["Access-Control-Allow-Origin"] = "*"
        requested_headers = request.headers.get("Access-Control-Request-Headers")
        response.headers["Access-Control-Allow-Headers"] = requested_headers or "Authorization, Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, PUT, PATCH, OPTIONS"
        if request.headers.get("Access-Control-Request-Private-Network"):
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

    @app.route("/api/v3/athlete/activities", methods=["GET", "OPTIONS"])
    def athlete_activities() -> Response:
        if request.method == "OPTIONS":
            return Response(status=204)
        with open_db(app) as conn:
            rows = [api_activity(row) for row in query_activities(conn)]
        rows = apply_pagination(rows)
        return jsonify(rows)

    @app.route("/api/v3/activities/<signed_int:numeric_id>", methods=["GET", "PUT", "PATCH", "OPTIONS"])
    def activity_detail(numeric_id: int) -> Response:
        if request.method == "OPTIONS":
            return Response(status=204)
        with open_db(app) as conn:
            row = conn.execute(
                "SELECT * FROM activities WHERE numeric_id = ?",
                (numeric_id,),
            ).fetchone()
            if row is None:
                return jsonify({"message": "Activity not found"}), 404
            if request.method in {"PUT", "PATCH"}:
                payload = request.get_json(silent=True) or {}
                if not isinstance(payload, dict):
                    return jsonify({"message": "Request body must be a JSON object"}), 400
                try:
                    apply_activity_update(
                        conn,
                        numeric_id,
                        payload,
                        app.config["GARMIN_CLIENT_FACTORY"],
                    )
                except ValueError as exc:
                    return jsonify({"message": str(exc)}), 400
                except GarminUpdateError as exc:
                    return jsonify({"message": str(exc)}), 502
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM activities WHERE numeric_id = ?",
                    (numeric_id,),
                ).fetchone()
            activity = api_activity(row)
            points = activity_points(conn, row["activity_uid"])
            if points:
                activity["map"] = {"summary_polyline": encode_polyline(points)}
        return jsonify(activity)

    @app.route("/api/v3/activities/<signed_int:numeric_id>/streams", methods=["GET", "OPTIONS"])
    def activity_streams(numeric_id: int) -> Response:
        if request.method == "OPTIONS":
            return Response(status=204)
        requested_keys = requested_stream_keys()
        with open_db(app) as conn:
            row = conn.execute(
                "SELECT activity_uid FROM activities WHERE numeric_id = ?",
                (numeric_id,),
            ).fetchone()
            if row is None:
                return jsonify({"message": "Activity not found"}), 404
            streams = activity_stream_data(conn, row["activity_uid"])
        if streams is None:
            return jsonify({} if parse_bool_query(request.args.get("key_by_type"), default=False) else [])
        response = [
            {"type": stream_type, "data": streams.get(stream_type) or []}
            for stream_type in requested_keys
            if stream_type in STREAM_KEYS
        ]
        if parse_bool_query(request.args.get("key_by_type"), default=False):
            return jsonify({item["type"]: item for item in response})
        return jsonify(response)

    @app.route("/api/v3/athlete", methods=["GET", "OPTIONS"])
    def athlete() -> Response:
        if request.method == "OPTIONS":
            return Response(status=204)
        with open_db(app) as conn:
            gear_rows = conn.execute(
                "SELECT id, name, type FROM gear ORDER BY name"
            ).fetchall()
        bikes = []
        shoes = []
        for row in gear_rows:
            item = {"id": row["id"], "name": row["name"]}
            if (row["type"] or "").lower() == "shoe":
                shoes.append(item)
            else:
                bikes.append(item)
        return jsonify({"id": "local-training-log", "username": "local-training-log", "bikes": bikes, "shoes": shoes})

    @app.route("/api/v3/gear/<gear_id>", methods=["GET", "OPTIONS"])
    def gear(gear_id: str) -> Response:
        if request.method == "OPTIONS":
            return Response(status=204)
        with open_db(app) as conn:
            row = conn.execute("SELECT * FROM gear WHERE id = ?", (gear_id,)).fetchone()
        if row is None:
            return jsonify({"id": gear_id, "name": gear_id})
        return jsonify({"id": row["id"], "name": row["name"], "type": row["type"]})

    @app.route("/health")
    def health() -> Response:
        with open_db(app) as conn:
            activity_count = conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
            file_count = conn.execute("SELECT COUNT(*) FROM activity_files").fetchone()[0]
            source_count = conn.execute("SELECT COUNT(*) FROM activity_sources").fetchone()[0]
            last_import = row_to_dict(conn.execute("SELECT * FROM imports ORDER BY id DESC LIMIT 1").fetchone())
        return jsonify(
            {
                "database": app.config["OPEN_SPORT_DB"],
                "activity_count": activity_count,
                "file_count": file_count,
                "source_count": source_count,
                "last_import": last_import,
            }
        )

    @app.route("/")
    def index() -> Response:
        return Response("Open Sport API is running. Use /api/v3/athlete/activities or /health.\n", mimetype="text/plain")

    return app


class SignedIntConverter(BaseConverter):
    regex = r"-?\d+"

    def to_python(self, value: str) -> int:
        return int(value)

    def to_url(self, value: Any) -> str:
        return str(value)


@contextmanager
def open_db(app: Flask):
    conn = connect(app.config["OPEN_SPORT_DB"])
    init_db(conn)
    try:
        yield conn
    finally:
        conn.close()


def query_activities(conn) -> list[Any]:
    return conn.execute("SELECT * FROM activities ORDER BY COALESCE(start_date_utc, start_date_local, '') DESC, numeric_id DESC").fetchall()


def api_activity(row) -> dict[str, Any]:
    sport_type = strava_sport_type(row["sport_type"])
    data = {
        "id": row["numeric_id"],
        "name": row["name"],
        "description": row["description"],
        "type": strava_activity_type(sport_type),
        "sport_type": sport_type,
        "start_date": row["start_date_utc"],
        "start_date_local": row["start_date_local"] or row["start_date_utc"],
        "distance": row["distance_m"],
        "moving_time": normalize_duration(row["moving_time_s"]),
        "elapsed_time": normalize_duration(row["elapsed_time_s"]),
        "average_speed": row["average_speed_mps"],
        "max_speed": row["max_speed_mps"],
        "average_heartrate": row["average_heartrate"],
        "max_heartrate": row["max_heartrate"],
        "average_cadence": row["average_cadence"],
        "average_watts": row["average_watts"],
        "weighted_average_watts": row["weighted_average_watts"],
        "calories": row["calories"],
        "suffer_score": row["suffer_score"] or row["relative_effort"],
        "total_elevation_gain": row["total_elevation_gain_m"],
        "gear_id": row["gear_id"],
        "gear_name": row["gear_name"] or "None",
        "commute": bool(row["commute"]),
        "private": bool(row["private"]),
        "start_latlng": latlng(row["start_lat"], row["start_lon"]),
        "end_latlng": latlng(row["end_lat"], row["end_lon"]),
        "start_lat": row["start_lat"],
        "start_lon": row["start_lon"],
        "end_lat": row["end_lat"],
        "end_lon": row["end_lon"],
        "bbox_north_lat": row["bbox_north_lat"],
        "bbox_east_lon": row["bbox_east_lon"],
        "bbox_south_lat": row["bbox_south_lat"],
        "bbox_west_lon": row["bbox_west_lon"],
        "elev_low": row["elev_low_m"],
        "elev_high": row["elev_high_m"],
        "map": {},
    }
    return data


def normalize_duration(value: Any) -> int | None:
    if value is None:
        return None
    return int(round(float(value)))


STRAVA_SPORT_TYPE_ALIASES = {
    "radfahrt": "Ride",
    "spaziergang": "Walk",
    "lauf": "Run",
    "laufen": "Run",
    "wanderung": "Hike",
    "wandern": "Hike",
    "mountainbike-fahrt": "MountainBikeRide",
    "gravel-radfahrt": "GravelRide",
    "gewichtstraining": "WeightTraining",
    "skitouren": "BackcountrySki",
    "skilanglaufen": "NordicSki",
    "schwimmen": "Swim",
    "stand-up-paddeln": "StandUpPaddling",
    "windsurfen": "Windsurf",
    "stufen-stepper": "StairStepper",
    "inlineskaten": "InlineSkate",
    "segeln": "Sail",
    "rollski": "RollerSki",
    "virtuelle radfahrt": "VirtualRide",
    "virtueller lauf": "VirtualRun",
    "training": "Workout",
    "cycling": "Ride",
    "gravel_cycling": "GravelRide",
    "hiking": "Hike",
    "mountain_biking": "MountainBikeRide",
    "running": "Run",
    "swimming": "Swim",
    "walking": "Walk",
}


STRAVA_ACTIVITY_TYPE_ROOTS = {
    "EMountainBikeRide": "Ride",
    "GravelRide": "Ride",
    "MountainBikeRide": "Ride",
    "TrailRun": "Run",
}


def strava_sport_type(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return STRAVA_SPORT_TYPE_ALIASES.get(text.lower(), text)


def strava_activity_type(sport_type: Any) -> str | None:
    normalized = strava_sport_type(sport_type)
    if normalized is None:
        return None
    return STRAVA_ACTIVITY_TYPE_ROOTS.get(normalized, normalized)


def latlng(lat: Any, lon: Any) -> list[float] | None:
    if lat is None or lon is None:
        return None
    return [float(lat), float(lon)]


def apply_pagination(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    after = request.args.get("after")
    if after:
        try:
            after_epoch = float(after)
        except ValueError:
            after_epoch = None
        if after_epoch is not None:
            rows = [
                row
                for row in rows
                if (iso_to_epoch(row.get("start_date")) or 0) > after_epoch
            ]
    per_page = bounded_int(request.args.get("per_page"), 200, 1, 200)
    page = bounded_int(request.args.get("page"), 1, 1, 1_000_000)
    start = (page - 1) * per_page
    return rows[start : start + per_page]


def bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def requested_stream_keys() -> list[str]:
    keys = request.args.get("keys")
    if not keys:
        return list(STREAM_KEYS)
    return [key.strip() for key in keys.split(",") if key.strip()]


def parse_bool_query(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def apply_activity_update(conn, numeric_id: int, payload: dict[str, Any], garmin_client_factory=create_garmin_client) -> None:
    normalized = normalize_activity_update(conn, payload)
    garmin_source = conn.execute(
        """
        SELECT activity_sources.id, activity_sources.source_activity_id,
               activity_sources.raw_payload_json
        FROM activity_sources
        JOIN activities USING (activity_uid)
        WHERE activities.numeric_id = ? AND activity_sources.source = 'garmin'
        ORDER BY activity_sources.id
        LIMIT 1
        """,
        (numeric_id,),
    ).fetchone()
    garmin_fields = {key: normalized[key] for key in ("name", "sport_type") if key in normalized}
    if garmin_source is not None and garmin_fields:
        source_activity_id = str(garmin_source["source_activity_id"] or "").strip()
        if not source_activity_id:
            raise GarminUpdateError("Garmin activity has no source activity ID")
        activity_type = update_garmin_activity(
            garmin_client_factory,
            source_activity_id,
            garmin_fields,
        )
        update_garmin_source_payload(conn, garmin_source, garmin_fields, activity_type)

    allowed = {
        "name": "name",
        "description": "description",
        "sport_type": "sport_type",
        "gear_id": "gear_id",
        "gear_name": "gear_name",
    }
    updates = []
    values = []
    for payload_key, column in allowed.items():
        if payload_key in normalized:
            updates.append(f"{column} = ?")
            values.append(normalized[payload_key])
    if not updates:
        return
    values.append(numeric_id)
    conn.execute(
        f"UPDATE activities SET {', '.join(updates)}, updated_at = CURRENT_TIMESTAMP WHERE numeric_id = ?",
        values,
    )
    if "gear_id" in normalized:
        gear_id = str(normalized["gear_id"] or "").strip()
        gear_name = str(normalized.get("gear_name") or gear_id).strip()
        if gear_id:
            conn.execute(
                """
                INSERT INTO gear (id, name, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET name = excluded.name, updated_at = CURRENT_TIMESTAMP
                """,
                (gear_id, gear_name or gear_id),
            )


def normalize_activity_update(conn, payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    if "sport_type" not in normalized and "type" in normalized:
        normalized["sport_type"] = normalized["type"]

    if "name" in normalized:
        normalized["name"] = str(normalized["name"] or "").strip()
        if not normalized["name"]:
            raise ValueError("Activity name cannot be empty")
    if "sport_type" in normalized:
        normalized["sport_type"] = str(normalized["sport_type"] or "").strip()
        if not normalized["sport_type"]:
            raise ValueError("Sport cannot be empty")

    if "gear_id" in normalized:
        gear_id = str(normalized["gear_id"] or "").strip()
        normalized["gear_id"] = gear_id or None
        if "gear_name" not in normalized:
            normalized["gear_name"] = lookup_gear_name(conn, gear_id) if gear_id else None
    elif "gear_name" in normalized and not str(normalized["gear_name"] or "").strip():
        normalized["gear_name"] = None

    return normalized


def update_garmin_source_payload(
    conn,
    garmin_source,
    payload: dict[str, Any],
    activity_type: dict[str, Any] | None,
) -> None:
    try:
        raw_payload = json.loads(garmin_source["raw_payload_json"] or "{}")
    except (TypeError, ValueError):
        raw_payload = {}
    if not isinstance(raw_payload, dict):
        raw_payload = {}
    if "name" in payload:
        raw_payload["activityName"] = payload["name"]
    if activity_type is not None:
        existing_type = raw_payload.get("activityType")
        if not isinstance(existing_type, dict):
            existing_type = {}
        raw_payload["activityType"] = {**existing_type, **activity_type}
    conn.execute(
        """
        UPDATE activity_sources
        SET raw_payload_json = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (json.dumps(raw_payload, ensure_ascii=False), garmin_source["id"]),
    )


def lookup_gear_name(conn, gear_id: str) -> str | None:
    row = conn.execute("SELECT name FROM gear WHERE id = ?", (gear_id,)).fetchone()
    if row is None:
        return None
    return row["name"]


def activity_points(conn, activity_uid: str) -> list[list[float]]:
    row = conn.execute(
        """
        SELECT local_path FROM activity_files
        WHERE activity_uid = ?
        ORDER BY id LIMIT 1
        """,
        (activity_uid,),
    ).fetchone()
    if row is None:
        return []
    try:
        streams = parse_activity_file(row["local_path"])
    except Exception:
        return []
    points = streams.get("latlng") or []
    return [[float(point[0]), float(point[1])] for point in points if len(point) >= 2]


def activity_stream_data(conn, activity_uid: str) -> dict[str, list[Any]] | None:
    row = conn.execute(
        """
        SELECT local_path FROM activity_files
        WHERE activity_uid = ?
        ORDER BY id LIMIT 1
        """,
        (activity_uid,),
    ).fetchone()
    if row is None:
        return None
    try:
        streams = parse_activity_file(row["local_path"])
    except Exception:
        return None
    return {key: list(streams.get(key) or []) for key in STREAM_KEYS}


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.getenv("PORT", "5050")))
