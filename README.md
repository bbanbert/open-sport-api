# Open Sport API

Local Strava-compatible API backed by SQLite activity metadata and local GPX/TCX/FIT files.

## Commands

```powershell
py -3.14 -m open_sport_api init-db
py -3.14 -m open_sport_api import-strava --path data\strava_export_7730135
py -3.14 -m open_sport_api sync-garmin --limit 100
py -3.14 -m open_sport_api import-file C:\path\activity.fit --source zepp
py -3.14 -m open_sport_api import-zepp --source root@10.0.0.1:/home/fit/zepp
py -3.14 -m open_sport_api backfill-bounds
py -3.14 -m open_sport_api serve --port 5050
```

Remote Zepp paths are case-sensitive and must match the directory name on the server.

The Zepp source can be stored in the local `.env` file:

```dotenv
ZEPP_SOURCE=root@217.154.16.159:/home/fit/zepp
```

Then the import command does not need a source argument:

```powershell
py -3.14 -m open_sport_api import-zepp
```

An explicit `--source` overrides the configured value. Remote imports use `--new-only`
by default: the remote directory is listed over SSH and only filenames not already
recorded as Zepp sources in SQLite are copied. Use `--all` to restore the copy-all
behavior.

Streams are parsed on request from files referenced in `activity_files`; stream arrays are not stored in SQLite.
