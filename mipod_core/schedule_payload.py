"""Schedule validation shared with the existing HA execution contract; no scheduler."""
from __future__ import annotations

import asyncio
import copy
import logging
import re
import uuid
from datetime import date, datetime, time as wall_time, timedelta, timezone
from unicodedata import category
from zoneinfo import ZoneInfo

DOMAIN = "mipod_voice"
TIMEZONE_NAME = "Asia/Taipei"
TAIPEI = ZoneInfo(TIMEZONE_NAME)
GRACE_SECONDS = 60
MAX_SCHEDULES = 100
MAX_HISTORY = 100
TICK_SECONDS = 15
URI_RE = re.compile(r"spotify:(?:track|playlist|album|artist):[A-Za-z0-9]{22}\Z")
TIME_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
LOGGER = logging.getLogger(__name__)


class DispatchFailure(Exception):
    """A known rejection before a scheduled action was confirmed."""

    def __init__(self, status: str, text: str):
        super().__init__(text)
        self.status = status
        self.text = text


class ScheduleNotFound(Exception):
    """A requested schedule ID does not exist."""


def _as_taipei(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("scheduler clock must be timezone-aware")
    return value.astimezone(TAIPEI)


def _parse_date(value: object) -> date:
    if not isinstance(value, str):
        raise ValueError("date must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("date must be YYYY-MM-DD") from None
    if parsed.isoformat() != value:
        raise ValueError("date must be YYYY-MM-DD")
    return parsed


def _parse_time(value: object) -> wall_time:
    if not isinstance(value, str) or not TIME_RE.fullmatch(value):
        raise ValueError("time must be HH:MM")
    hour, minute = (int(part) for part in value.split(":"))
    return wall_time(hour, minute)


def validate_event(event: object) -> dict:
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise ValueError("event must be an object with a supported type")
    kind = event["type"]
    if kind == "music_play":
        if set(event) != {"type", "uri"} or not isinstance(event["uri"], str) or not URI_RE.fullmatch(event["uri"]):
            raise ValueError("music_play requires a Spotify URI")
        return {"type": kind, "uri": event["uri"]}
    if kind == "music_stop":
        if set(event) != {"type"}:
            raise ValueError("music_stop does not accept extra fields")
        return {"type": kind}
    if kind == "volume":
        if set(event) != {"type", "volume"} or type(event["volume"]) is not int or not 0 <= event["volume"] <= 100:
            raise ValueError("volume must be an integer from 0 to 100")
        return {"type": kind, "volume": event["volume"]}
    if kind == "lights":
        if set(event) != {"type", "light", "on"}:
            raise ValueError("lights requires light and on")
        if event["light"] not in ("dadeng", "xuanguan") or type(event["on"]) is not bool:
            raise ValueError("unsupported light or target state")
        return {"type": kind, "light": event["light"], "on": event["on"]}
    if kind == "tts":
        if set(event) != {"type", "text"} or not isinstance(event["text"], str):
            raise ValueError("tts requires text")
        text = event["text"].strip()
        if not 1 <= len(text) <= 800 or any(category(char) == "Cc" for char in text):
            raise ValueError("tts text must contain 1 to 800 printable characters")
        return {"type": kind, "text": text}
    raise ValueError("unsupported event type")


def validate_schedule(value: object, *, now: datetime | None = None, allow_past: bool = False) -> dict:
    required = {"name", "enabled", "kind", "date", "time", "weekdays", "event"}
    if not isinstance(value, dict) or not required.issubset(value) or set(value) - (required | {"id"}):
        raise ValueError("invalid schedule fields")
    schedule_id = value.get("id")
    if schedule_id is not None:
        if not isinstance(schedule_id, str):
            raise ValueError("id must be a UUID")
        try:
            schedule_id = str(uuid.UUID(schedule_id))
        except (ValueError, AttributeError):
            raise ValueError("id must be a UUID") from None
    name = value["name"]
    if not isinstance(name, str):
        raise ValueError("name must be text")
    name = name.strip()
    if not 1 <= len(name) <= 80 or any(category(char) == "Cc" for char in name):
        raise ValueError("name must contain 1 to 80 printable characters")
    if type(value["enabled"]) is not bool:
        raise ValueError("enabled must be a boolean")
    kind = value["kind"]
    if kind not in ("once", "weekly"):
        raise ValueError("kind must be once or weekly")
    parsed_time = _parse_time(value["time"])
    weekdays = value["weekdays"]
    if not isinstance(weekdays, list) or any(type(day) is not int or day not in range(1, 8) for day in weekdays):
        raise ValueError("weekdays must contain ISO weekday integers")
    if len(set(weekdays)) != len(weekdays):
        raise ValueError("weekdays must be unique")
    if kind == "once":
        parsed_date = _parse_date(value["date"])
        if weekdays:
            raise ValueError("once schedules cannot have weekdays")
        if value["enabled"] and not allow_past and now is not None:
            local_now = _as_taipei(now)
            due = datetime.combine(parsed_date, parsed_time, TAIPEI)
            if due <= local_now:
                raise ValueError("once schedule must be in the future")
        date_value = parsed_date.isoformat()
    else:
        if value["date"] is not None or not weekdays:
            raise ValueError("weekly schedules require weekdays and a null date")
        date_value = None
    normalized = {
        "name": name,
        "enabled": value["enabled"],
        "kind": kind,
        "date": date_value,
        "time": parsed_time.strftime("%H:%M"),
        "weekdays": sorted(weekdays),
        "event": validate_event(value["event"]),
    }
    if schedule_id is not None:
        normalized["id"] = schedule_id
    return normalized

