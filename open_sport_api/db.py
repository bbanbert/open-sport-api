from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path("data/open_sport.sqlite")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS id_sequences (
    name TEXT PRIMARY KEY,
    next_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS activities (
    activity_uid TEXT PRIMARY KEY,
    numeric_id INTEGER UNIQUE NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    sport_type TEXT,
    gear_id TEXT,
    gear_name TEXT,
    commute INTEGER NOT NULL DEFAULT 0,
    private INTEGER NOT NULL DEFAULT 0,
    visibility TEXT,
    start_date_utc TEXT,
    start_date_local TEXT,
    timezone TEXT,
    elapsed_time_s REAL,
    moving_time_s REAL,
    distance_m REAL,
    total_elevation_gain_m REAL,
    elev_low_m REAL,
    elev_high_m REAL,
    average_speed_mps REAL,
    max_speed_mps REAL,
    average_heartrate REAL,
    max_heartrate REAL,
    average_cadence REAL,
    max_cadence REAL,
    average_watts REAL,
    weighted_average_watts REAL,
    calories REAL,
    relative_effort REAL,
    suffer_score REAL,
    start_lat REAL,
    start_lon REAL,
    end_lat REAL,
    end_lon REAL,
    bbox_north_lat REAL,
    bbox_east_lon REAL,
    bbox_south_lat REAL,
    bbox_west_lon REAL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS activity_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_uid TEXT NOT NULL,
    source TEXT NOT NULL,
    source_activity_id TEXT,
    source_filename TEXT,
    file_sha256 TEXT,
    source_identity_key TEXT NOT NULL UNIQUE,
    raw_payload_json TEXT,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (activity_uid) REFERENCES activities(activity_uid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_uid TEXT NOT NULL,
    source TEXT NOT NULL,
    local_path TEXT NOT NULL,
    original_path TEXT,
    file_format TEXT NOT NULL,
    compression TEXT,
    file_sha256 TEXT,
    size_bytes INTEGER,
    mtime REAL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(activity_uid, local_path),
    FOREIGN KEY (activity_uid) REFERENCES activities(activity_uid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gear (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT,
    source TEXT,
    raw_payload_json TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_path TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    inserted_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    warning_count INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_activities_numeric_id ON activities(numeric_id);
CREATE INDEX IF NOT EXISTS idx_activities_start_date ON activities(start_date_utc);
CREATE INDEX IF NOT EXISTS idx_activity_sources_uid ON activity_sources(activity_uid);
CREATE INDEX IF NOT EXISTS idx_activity_files_uid ON activity_files(activity_uid);
CREATE INDEX IF NOT EXISTS idx_activity_files_hash ON activity_files(file_sha256);
"""


def connect(db_path: str | Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    if path.parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(activities)")}
    for column in ("bbox_north_lat", "bbox_east_lon", "bbox_south_lat", "bbox_west_lon"):
        if column not in columns:
            conn.execute(f"ALTER TABLE activities ADD COLUMN {column} REAL")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}
