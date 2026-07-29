from __future__ import annotations

import sqlite3
import uuid


NEGATIVE_ID_START = -1_000_000_000_001


def new_activity_uid() -> str:
    if hasattr(uuid, "uuid7"):
        return str(uuid.uuid7())
    return str(uuid.uuid4())


def ensure_sequence(conn: sqlite3.Connection, name: str, start: int = NEGATIVE_ID_START) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO id_sequences (name, next_id) VALUES (?, ?)",
        (name, start),
    )


def allocate_numeric_id(conn: sqlite3.Connection, name: str = "activity_numeric_id") -> int:
    ensure_sequence(conn, name)
    row = conn.execute(
        "SELECT next_id FROM id_sequences WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"ID sequence was not initialized: {name}")
    numeric_id = int(row["next_id"])
    conn.execute(
        "UPDATE id_sequences SET next_id = ? WHERE name = ?",
        (numeric_id - 1, name),
    )
    return numeric_id
