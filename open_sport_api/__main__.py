from __future__ import annotations

import argparse
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from .app import create_app
from .db import DEFAULT_DB_PATH, connect, init_db
from .importers import (
    backfill_activity_bounds,
    cleanup_backcountry_gear,
    import_file,
    import_strava_export,
    import_zepp,
    sync_garmin,
)
from .util import load_dotenv_file


def main() -> None:
    load_dotenv_file()

    parser = argparse.ArgumentParser(prog="open_sport_api")
    parser.add_argument("--db", default=os.getenv("OPEN_SPORT_DB", str(DEFAULT_DB_PATH)))
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init-db")
    backfill_bounds = subparsers.add_parser("backfill-bounds")
    backfill_bounds.add_argument("--workers", type=int)
    subparsers.add_parser("cleanup-backcountry-gear")

    import_strava = subparsers.add_parser("import-strava")
    import_strava.add_argument("--path", required=True)

    import_one = subparsers.add_parser("import-file")
    import_one.add_argument("path")
    import_one.add_argument("--source", default="file")
    import_one.add_argument("--source-activity-id")

    zepp = subparsers.add_parser("import-zepp")
    zepp.add_argument("--source", default=os.getenv("ZEPP_SOURCE"))
    zepp.add_argument("--inbox", default="data/inbox/zepp")
    zepp_mode = zepp.add_mutually_exclusive_group()
    zepp_mode.add_argument(
        "--new-only",
        dest="new_only",
        action="store_true",
        help="copy only files not already imported (default)",
    )
    zepp_mode.add_argument(
        "--all",
        dest="new_only",
        action="store_false",
        help="copy all matching remote files before importing",
    )
    zepp.set_defaults(new_only=True)

    garmin = subparsers.add_parser("sync-garmin")
    garmin.add_argument("--limit", type=int, default=100)
    garmin.add_argument("--download-dir", default="data/files/garmin")
    garmin.add_argument("--tokenstore")

    serve = subparsers.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=int(os.getenv("PORT", "5050")))
    serve.add_argument("--debug", action="store_true")

    args = parser.parse_args()

    if args.command == "import-zepp" and not args.source:
        parser.error("import-zepp requires --source or ZEPP_SOURCE in .env")

    if args.command == "serve":
        app = create_app(args.db)
        app.run(host=args.host, port=args.port, debug=args.debug)
        return

    try:
        if args.command in {"backfill-bounds", "cleanup-backcountry-gear"}:
            db_path = Path(args.db)
            backup_path = db_path.with_name(f"{db_path.name}.backup-{datetime.now():%Y%m%d-%H%M%S}")
            with sqlite3.connect(db_path) as source, sqlite3.connect(backup_path) as backup:
                source.backup(backup)
            print(f"Backup: {backup_path}")
        with connect(args.db) as conn:
            init_db(conn)
            if args.command == "init-db":
                conn.commit()
                print(f"Initialized {args.db}")
            elif args.command == "import-strava":
                counts = import_strava_export(conn, args.path)
                print(counts)
            elif args.command == "backfill-bounds":
                counts = backfill_activity_bounds(conn, workers=args.workers)
                conn.commit()
                print(counts)
            elif args.command == "cleanup-backcountry-gear":
                updated = cleanup_backcountry_gear(conn)
                conn.commit()
                print({"updated": updated})
            elif args.command == "import-file":
                uid = import_file(conn, args.path, source=args.source, source_activity_id=args.source_activity_id)
                print(uid)
            elif args.command == "import-zepp":
                counts = import_zepp(conn, args.source, inbox=args.inbox, new_only=args.new_only)
                print(counts)
            elif args.command == "sync-garmin":
                counts = sync_garmin(conn, limit=args.limit, download_dir=args.download_dir, tokenstore=args.tokenstore)
                print(counts)
    except (FileNotFoundError, RuntimeError) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
