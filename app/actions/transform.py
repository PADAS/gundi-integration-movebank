import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from dateutil.parser import parse as parse_date

from app.actions.configurations import DEFAULT_SUBJECT_TYPE

logger = logging.getLogger(__name__)


def _ensure_utc(val: datetime) -> datetime:
    return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)


def human_friendly_timedelta(td: timedelta) -> str:
    """Format a timedelta as e.g. '2d, 3h, 4m' (sub-minute becomes '0m')."""
    if td < timedelta(0):
        return "-" + human_friendly_timedelta(-td)
    days = td.days
    hours, remainder = divmod(td.seconds, 3600)
    minutes, _ = divmod(remainder, 60)

    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    return ", ".join(parts) if parts else "0m"


def chunks(items: list, n: int):
    if n <= 0:
        raise ValueError(f"chunk size must be a positive integer, got {n}")
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _is_valid_coordinate_pair(*, lat: float, lon: float) -> bool:
    """Same acceptance rule as Gundi's Sensors API: finite values within
    +-90 latitude and +-180 longitude (NaN fails every comparison)."""
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def build_observation(*, event: dict, device_name: str, subject_type: str = DEFAULT_SUBJECT_TYPE) -> Optional[dict]:
    """Transform one Movebank event record into a Gundi v2 observation dict.

    Returns None for events that can't be used (bad timestamp, no individual_id,
    or future-dated).
    """
    try:
        recorded_at = _ensure_utc(parse_date(event.get("timestamp")))
    except Exception:
        logger.warning(f"unable to parse timestamp: {event.get('timestamp')}")
        return None

    # Everything except coordinates and timestamp goes to additional, so it's
    # available for analysis in the destination.
    additional = {k: v for k, v in event.items() if k not in ("location_long", "location_lat", "timestamp")}

    if update_ts := event.get("update_ts"):
        try:
            updated_at = _ensure_utc(parse_date(update_ts))
            additional["update_latency"] = human_friendly_timedelta(updated_at - recorded_at)
        except Exception:
            pass

    individual_id = event.get("individual_id")
    lon, lat = event.get("location_long"), event.get("location_lat")

    # Records without coordinates (e.g. accessory-measurements) are stored at
    # (0, 0) with a +1ms shift, so they don't collide with a GPS observation at
    # the same timestamp. Revisit when observations can be updated in EarthRanger.
    # Only genuinely missing values count as "no coordinates" — Movebank CSV
    # rows carry coordinates as strings, and a real "0.0" must not be fudged.
    if lon in (None, "") or lat in (None, ""):
        x, y = 0.0, 0.0
        recorded_at += timedelta(milliseconds=1)
    else:
        try:
            x, y = float(lon), float(lat)
        except (TypeError, ValueError):
            logger.warning(f"unable to parse coordinates: lon={lon!r} lat={lat!r}")
            return None
        if not _is_valid_coordinate_pair(lat=y, lon=x):
            # A fix outside +-90/+-180 (or NaN/inf, which float() accepts) is
            # no fix at all. Gundi's Sensors API rejects the WHOLE batch over a
            # single one, and that happens before the individual's cursors are
            # saved, so the same window would be refetched and fail on every
            # tick. Treat it like a missing fix, keeping the raw values in
            # `additional` for diagnosis in the destination.
            logger.warning(f"coordinates out of range, storing at (0, 0): lon={lon!r} lat={lat!r}")
            additional["location_lat"], additional["location_long"] = lat, lon
            x, y = 0.0, 0.0
            recorded_at += timedelta(milliseconds=1)

    if not individual_id or recorded_at > datetime.now(tz=timezone.utc):
        return None

    additional["subject_name"] = device_name
    additional["loaded_at"] = datetime.now(tz=timezone.utc).isoformat()  # fudge to avoid duplicate drop

    return {
        "source": individual_id,
        "source_name": device_name,
        "type": "tracking-device",
        "subject_type": subject_type,
        "recorded_at": recorded_at.isoformat(),
        "location": {"lat": y, "lon": x},
        "additional": additional,
    }
