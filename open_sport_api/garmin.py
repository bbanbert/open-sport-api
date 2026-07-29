from __future__ import annotations

import os
from typing import Any, Callable

from .util import load_dotenv_file


GARMIN_TYPE_KEY_ALIASES = {
    "backcountryski": "backcountry_skiing",
    "crossfit": "hiit",
    "gravelride": "gravel_cycling",
    "hike": "hiking",
    "inlineskate": "inline_skating",
    "mountainbikeride": "mountain_biking",
    "nordicski": "cross_country_skiing_ws",
    "ride": "cycling",
    "run": "running",
    "sail": "sailing_v2",
    "stairstepper": "stair_climbing",
    "standuppaddling": "stand_up_paddleboarding_v2",
    "swim": "swimming",
    "virtualride": "virtual_ride",
    "virtualrun": "virtual_run",
    "walk": "walking",
    "weighttraining": "strength_training",
    "windsurf": "windsurfing_v2",
    "workout": "indoor_cardio",
    "yoga": "yoga",
}


class GarminUpdateError(RuntimeError):
    """Raised when an activity edit cannot be synchronized to Garmin Connect."""


def create_garmin_client(tokenstore: str | None = None):
    load_dotenv_file()

    try:
        from garminconnect import Garmin
    except ImportError as exc:
        raise RuntimeError("Garmin access requires garminconnect and curl-cffi") from exc

    tokenstore = tokenstore or os.getenv("GARMIN_TOKENSTORE") or os.getenv("GARMINTOKENS") or ".garmin_tokens"
    email = os.getenv("GARMIN_EMAIL")
    password = os.getenv("GARMIN_PASSWORD")
    client = Garmin()
    try:
        client.login(tokenstore)
    except Exception:
        if not email or not password:
            raise RuntimeError("Garmin login failed and GARMIN_EMAIL/GARMIN_PASSWORD are not set")
        client = Garmin(email, password)
        client.login(tokenstore)
    return client


def resolve_garmin_activity_type(client: Any, sport_type: str) -> dict[str, Any]:
    requested = sport_type.strip()
    type_key = GARMIN_TYPE_KEY_ALIASES.get(requested.casefold(), requested.casefold())
    try:
        activity_types = client.get_activity_types()
    except Exception as exc:
        raise GarminUpdateError("Could not load activity types from Garmin Connect") from exc
    if not isinstance(activity_types, list):
        raise GarminUpdateError("Garmin Connect did not return its activity type catalog")

    for activity_type in activity_types:
        if not isinstance(activity_type, dict):
            continue
        candidate_key = str(activity_type.get("typeKey") or "")
        if candidate_key.casefold() != type_key:
            continue
        if activity_type.get("typeId") is None or activity_type.get("parentTypeId") is None:
            break
        return {
            "typeId": int(activity_type["typeId"]),
            "typeKey": candidate_key,
            "parentTypeId": int(activity_type["parentTypeId"]),
        }

    raise ValueError(f"Sport '{sport_type}' is not supported by Garmin Connect")


def update_garmin_activity(
    client_factory: Callable[[], Any],
    activity_id: str,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    try:
        client = client_factory()
    except Exception as exc:
        raise GarminUpdateError("Could not authenticate with Garmin Connect") from exc

    activity_type = None
    if "sport_type" in payload:
        activity_type = resolve_garmin_activity_type(client, payload["sport_type"])

    try:
        if "name" in payload:
            client.set_activity_name(activity_id, payload["name"])
        if activity_type is not None:
            client.set_activity_type(
                activity_id,
                activity_type["typeId"],
                activity_type["typeKey"],
                activity_type["parentTypeId"],
            )
    except Exception as exc:
        raise GarminUpdateError("Garmin Connect rejected the activity update") from exc

    return activity_type
