from __future__ import annotations

import sqlite3
import unittest

from open_sport_api.db import SCHEMA_SQL, init_db


class DatabaseMigrationTests(unittest.TestCase):
    def test_init_db_adds_bounds_to_existing_activities_table(self) -> None:
        conn = sqlite3.connect(":memory:")
        old_schema = "\n".join(line for line in SCHEMA_SQL.splitlines() if "bbox_" not in line)
        conn.executescript(old_schema)

        init_db(conn)
        init_db(conn)

        columns = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(activities)")}
        for name in ("bbox_north_lat", "bbox_east_lon", "bbox_south_lat", "bbox_west_lon"):
            self.assertEqual(columns[name], "REAL")


if __name__ == "__main__":
    unittest.main()
