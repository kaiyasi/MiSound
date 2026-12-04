"""Persistent, allow-listed schedules managed by Home Assistant."""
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


def occurrence_at(schedule: dict, now: datetime) -> datetime | None:
    """Return the due occurrence for today, or an expired one-time occurrence."""
    if not schedule.get("enabled"):
        return None
    local_now = _as_taipei(now)
    parsed_time = _parse_time(schedule["time"])
    if schedule["kind"] == "once":
        scheduled_date = _parse_date(schedule["date"])
        if scheduled_date > local_now.date():
            return None
        due = datetime.combine(scheduled_date, parsed_time, TAIPEI)
        return due if due <= local_now else None
    if local_now.isoweekday() not in schedule["weekdays"]:
        return None
    due = datetime.combine(local_now.date(), parsed_time, TAIPEI)
    return due if due <= local_now else None


def next_occurrence(schedule: dict, now: datetime) -> datetime | None:
    if not schedule.get("enabled"):
        return None
    local_now = _as_taipei(now)
    parsed_time = _parse_time(schedule["time"])
    if schedule["kind"] == "once":
        day = _parse_date(schedule["date"])
        due = datetime.combine(day, parsed_time, TAIPEI)
        if due >= local_now or 0 <= (local_now - due).total_seconds() <= GRACE_SECONDS:
            return due
        return None
    for offset in range(8):
        day = local_now.date() + timedelta(days=offset)
        if day.isoweekday() not in schedule["weekdays"]:
            continue
        due = datetime.combine(day, parsed_time, TAIPEI)
        if due >= local_now or (offset == 0 and 0 <= (local_now - due).total_seconds() <= GRACE_SECONDS):
            return due
    return None


def _occurrence_key(schedule_id: str, due: datetime) -> str:
    local_due = _as_taipei(due)
    return f"{schedule_id}:{TIMEZONE_NAME}:{local_due:%Y-%m-%dT%H:%M}"


def _public_schedule(schedule: dict, now: datetime) -> dict:
    next_at = next_occurrence(schedule, now)
    return {
        "id": schedule["id"],
        "name": schedule["name"],
        "enabled": schedule["enabled"],
        "kind": schedule["kind"],
        "date": schedule["date"],
        "time": schedule["time"],
        "weekdays": list(schedule["weekdays"]),
        "event": copy.deepcopy(schedule["event"]),
        "next_at": next_at.isoformat() if next_at else None,
        "last_result": copy.deepcopy(schedule.get("_last_result")),
    }


def _validate_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("invalid schedule timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("invalid schedule timestamp") from None
    if parsed.tzinfo is None:
        raise ValueError("schedule timestamp must include a timezone")
    return parsed


def _validate_status(value: object) -> str:
    if value not in ("unknown", "missed", "success", "failed"):
        raise ValueError("invalid schedule status")
    return value


def _validate_last_result(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"at", "status", "text"}:
        raise ValueError("invalid last result")
    at = _validate_timestamp(value["at"])
    status = _validate_status(value["status"])
    text = value["text"]
    if not isinstance(text, str) or not text or len(text) > 1000:
        raise ValueError("invalid last result text")
    return {"at": at.isoformat(), "status": status, "text": text}


def _validate_state(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"schedules", "history"}:
        raise ValueError("invalid schedule store")
    schedules = value["schedules"]
    history = value["history"]
    if not isinstance(schedules, list) or len(schedules) > MAX_SCHEDULES or not isinstance(history, list):
        raise ValueError("invalid schedule store lists")
    normalized = []
    seen = set()
    for stored in schedules:
        allowed = {"name", "enabled", "kind", "date", "time", "weekdays", "event", "id",
                   "_last_occurrence", "_last_result"}
        if not isinstance(stored, dict) or set(stored) - allowed:
            raise ValueError("invalid stored schedule fields")
        public = validate_schedule(
            {key: stored[key] for key in allowed - {"_last_occurrence", "_last_result"} if key in stored},
            allow_past=True,
        )
        schedule_id = public.get("id")
        if not schedule_id or schedule_id in seen:
            raise ValueError("invalid or duplicate schedule id")
        seen.add(schedule_id)
        occurrence = stored.get("_last_occurrence")
        if occurrence is not None:
            if not isinstance(occurrence, dict) or set(occurrence) != {"key", "at", "status"}:
                raise ValueError("invalid stored occurrence")
            occurrence_at = _validate_timestamp(occurrence["at"])
            occurrence_status = _validate_status(occurrence["status"])
            key = occurrence["key"]
            if not isinstance(key, str) or key != _occurrence_key(schedule_id, occurrence_at):
                raise ValueError("invalid stored occurrence key")
            public["_last_occurrence"] = {
                "key": key, "at": occurrence_at.isoformat(), "status": occurrence_status,
            }
        if "_last_result" in stored:
            public["_last_result"] = _validate_last_result(stored["_last_result"])
        normalized.append(public)
    clean_history = []
    for item in history[-MAX_HISTORY:]:
        if not isinstance(item, dict) or set(item) != {"schedule_id", "name", "at", "status", "text", "_key"}:
            raise ValueError("invalid schedule history")
        try:
            schedule_id = str(uuid.UUID(item["schedule_id"]))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid history schedule id") from None
        name = item["name"]
        text = item["text"]
        key = item["_key"]
        at = _validate_timestamp(item["at"])
        status = _validate_status(item["status"])
        if (not isinstance(name, str) or not 1 <= len(name) <= 80
                or not isinstance(text, str) or len(text) > 1000
                or not isinstance(key, str) or key != _occurrence_key(schedule_id, at)):
            raise ValueError("invalid schedule history fields")
        clean_history.append({
            "schedule_id": schedule_id, "name": name, "at": at.isoformat(),
            "status": status, "text": text, "_key": key,
        })
    return {"schedules": normalized, "history": clean_history}


class ScheduleRuntime:
    """Small HA-independent runtime; persistence is committed before dispatch."""

    def __init__(self, store, data: dict, dispatch, clock=None):
        self.store = store
        self.data = _validate_state(data)
        self.dispatch = dispatch
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.lock = asyncio.Lock()
        self.run_lock = asyncio.Lock()

    async def _commit_locked(self, data: dict) -> None:
        await self.store.async_save(data)
        self.data = data

    async def snapshot(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        local_now = _as_taipei(now)
        async with self.lock:
            return {
                "ok": True,
                "timezone": TIMEZONE_NAME,
                "schedules": [_public_schedule(row, local_now) for row in self.data["schedules"]],
                "history": [
                    {key: copy.deepcopy(value) for key, value in row.items() if not key.startswith("_")}
                    for row in reversed(self.data["history"])
                ],
            }

    async def mutate(self, data: dict) -> dict:
        action = data.get("action")
        now = self.clock()
        async with self.lock:
            updated = copy.deepcopy(self.data)
            if action == "upsert" and set(data) == {"action", "schedule"}:
                schedule = validate_schedule(data["schedule"], now=now)
                schedule_id = schedule.get("id")
                found = next((i for i, row in enumerate(updated["schedules"]) if row["id"] == schedule_id), None) if schedule_id else None
                if schedule_id and found is None:
                    raise ScheduleNotFound("schedule not found")
                if found is None and len(updated["schedules"]) >= MAX_SCHEDULES:
                    raise OverflowError("schedule limit reached")
                previous = updated["schedules"][found] if found is not None else {}
                schedule["id"] = schedule_id or str(uuid.uuid4())
                for field in ("_last_occurrence", "_last_result"):
                    if field in previous:
                        schedule[field] = copy.deepcopy(previous[field])
                if found is None:
                    updated["schedules"].append(schedule)
                else:
                    updated["schedules"][found] = schedule
            elif action == "enable" and set(data) == {"action", "id", "enabled"}:
                if type(data["enabled"]) is not bool or not isinstance(data["id"], str):
                    raise ValueError("invalid enable request")
                try:
                    schedule_id = str(uuid.UUID(data["id"]))
                except (ValueError, AttributeError):
                    raise ValueError("invalid schedule id") from None
                row = next((item for item in updated["schedules"] if item["id"] == schedule_id), None)
                if row is None:
                    raise ScheduleNotFound("schedule not found")
                if data["enabled"] and row["kind"] == "once":
                    due = datetime.combine(_parse_date(row["date"]), _parse_time(row["time"]), TAIPEI)
                    if due <= _as_taipei(now):
                        raise ValueError("once schedule must be in the future")
                row["enabled"] = data["enabled"]
            elif action == "delete" and set(data) == {"action", "id"}:
                if not isinstance(data["id"], str):
                    raise ValueError("invalid schedule id")
                try:
                    schedule_id = str(uuid.UUID(data["id"]))
                except (ValueError, AttributeError):
                    raise ValueError("invalid schedule id") from None
                before = len(updated["schedules"])
                updated["schedules"] = [row for row in updated["schedules"] if row["id"] != schedule_id]
                if len(updated["schedules"]) == before:
                    raise ScheduleNotFound("schedule not found")
            else:
                raise ValueError("unsupported schedule action")
            await self._commit_locked(updated)
        return await self.snapshot()

    async def _finish(self, key: str, status: str, text: str) -> None:
        async with self.lock:
            updated = copy.deepcopy(self.data)
            history = next((item for item in reversed(updated["history"]) if item.get("_key") == key), None)
            if history is None:
                return
            history["status"] = status
            history["text"] = text
            for row in updated["schedules"]:
                occurrence = row.get("_last_occurrence")
                if occurrence and occurrence.get("key") == key:
                    occurrence["status"] = status
                    row["_last_result"] = {"at": history["at"], "status": status, "text": text}
                    break
            try:
                await self._commit_locked(updated)
            except Exception:
                # The durable claim remains "unknown"; never replay it after restart.
                LOGGER.exception("Could not persist scheduled action result")

    async def run_due(self, now: datetime | None = None) -> None:
        if self.run_lock.locked():
            return
        async with self.run_lock:
            async with self.lock:
                schedule_ids = [row["id"] for row in self.data["schedules"]]
            for schedule_id in schedule_ids:
                current_now = now or self.clock()
                local_now = _as_taipei(current_now)
                async with self.lock:
                    row = next((item for item in self.data["schedules"] if item["id"] == schedule_id), None)
                    if row is None:
                        continue
                    due = occurrence_at(row, current_now)
                    if due is None:
                        continue
                    key = _occurrence_key(schedule_id, due)
                    previous = row.get("_last_occurrence") or {}
                    try:
                        previous_at = datetime.fromisoformat(previous["at"]) if previous.get("at") else None
                    except (TypeError, ValueError):
                        previous_at = None
                    if previous.get("key") == key or (previous_at is not None and _as_taipei(due) <= _as_taipei(previous_at)):
                        continue
                    late = (local_now - due).total_seconds()
                    missed = late > GRACE_SECONDS
                    status = "missed" if missed else "unknown"
                    text = "已超過 60 秒執行期限，標記為錯過且不補執行。" if missed else "執行結果尚未確認；若服務中斷，不會自動重送。"
                    updated = copy.deepcopy(self.data)
                    claimed = next(item for item in updated["schedules"] if item["id"] == schedule_id)
                    claim = {"key": key, "at": due.isoformat(), "status": status}
                    claimed["_last_occurrence"] = claim
                    claimed["_last_result"] = {"at": due.isoformat(), "status": status, "text": text}
                    if claimed["kind"] == "once":
                        claimed["enabled"] = False
                    history = {
                        "schedule_id": schedule_id,
                        "name": claimed["name"],
                        "at": due.isoformat(),
                        "status": status,
                        "text": text,
                        "_key": key,
                    }
                    updated["history"].append(history)
                    updated["history"] = updated["history"][-MAX_HISTORY:]
                    try:
                        await self._commit_locked(updated)
                    except Exception:
                        LOGGER.exception("Could not persist scheduled occurrence claim; action skipped")
                        continue
                    event = copy.deepcopy(claimed["event"])
                if missed:
                    continue
                try:
                    outcome = await self.dispatch(event)
                    if not isinstance(outcome, dict) or outcome.get("ok") is not True:
                        raise DispatchFailure("unknown", "執行結果尚未確認；不會自動重試。")
                    result_text = outcome.get("text")
                    if not isinstance(result_text, str) or not result_text:
                        result_text = "排程動作已完成。"
                    result_status = "success"
                except DispatchFailure as error:
                    result_status, result_text = error.status, error.text
                except Exception as error:
                    LOGGER.warning("Scheduled action outcome unknown (%s)", type(error).__name__)
                    result_status = "unknown"
                    result_text = "服務中斷或未能確認結果；為避免重複，不會自動重試。"
                await self._finish(key, result_status, result_text)


def _validate_loaded(value: object) -> dict:
    if value is None:
        return {"schedules": [], "history": []}
    return _validate_state(value)


async def async_register_schedules(hass, settings, set_light):
    """Register the authenticated API and the 15-second persistent scheduler."""
    import aiohttp
    from aiohttp import web
    from homeassistant.components.http import HomeAssistantView
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    from homeassistant.helpers.event import async_track_time_interval
    from homeassistant.helpers.storage import Store

    store = Store(hass, 1, "mipod_schedules")

    async def proxy(path: str, payload: dict) -> dict:
        if not settings.get("spotify_url") or not settings.get("spotify_token"):
            raise DispatchFailure("failed", "音響連線尚未設定，排程未執行。")
        try:
            async with async_get_clientsession(hass).post(
                settings["spotify_url"] + path,
                json=payload,
                headers={"Authorization": "Bearer " + settings["spotify_token"]},
                timeout=aiohttp.ClientTimeout(total=90 if path == "/speak" else 25),
            ) as response:
                response.raise_for_status()
                result = await response.json()
        except Exception:
            raise DispatchFailure("unknown", "音響連線中斷，執行結果尚未確認；不會自動重試。") from None
        if not isinstance(result, dict):
            raise DispatchFailure("unknown", "音響回傳格式無效，執行結果尚未確認；不會自動重試。")
        return result

    async def ensure_audio_available():
        try:
            result = await proxy("/alarms", {"action": "list"})
        except DispatchFailure:
            raise DispatchFailure("failed", "無法確認小愛鬧鐘狀態，音訊排程未執行且不會重試。") from None
        if result.get("ok") is not True or "active" not in result:
            raise DispatchFailure("failed", "無法確認小愛鬧鐘狀態，音訊排程未執行且不會重試。")
        if result.get("active") is not None:
            raise DispatchFailure("failed", "小愛鬧鐘正在執行，音訊排程未執行且不會重試。")

    async def dispatch(event: dict) -> dict:
        kind = event["type"]
        if kind in {"music_play", "music_stop", "volume", "tts"}:
            await ensure_audio_available()
        if kind == "music_play":
            if hass.states.get("media_player.mipod_spotify") is None:
                raise DispatchFailure("failed", "找不到小愛 Spotify 播放器，排程未執行。")
            if not hass.services.has_service("media_player", "play_media"):
                raise DispatchFailure("failed", "HA 音樂服務尚未載入，排程未執行。")
            try:
                await hass.services.async_call(
                    "media_player", "play_media",
                    {"entity_id": "media_player.mipod_spotify", "media_content_type": "music", "media_content_id": event["uri"]},
                    blocking=True,
                )
            except Exception:
                raise DispatchFailure("unknown", "Spotify 播放結果尚未確認；不會自動重試。") from None
            return {"ok": True, "text": "Spotify 播放已確認。"}
        if kind == "music_stop":
            if hass.states.get("media_player.mipod_spotify") is None:
                raise DispatchFailure("failed", "找不到小愛 Spotify 播放器，排程未執行。")
            if not hass.services.has_service("media_player", "media_stop"):
                raise DispatchFailure("failed", "HA 停止音樂服務尚未載入，排程未執行。")
            try:
                await hass.services.async_call(
                    "media_player", "media_stop", {"entity_id": "media_player.mipod_spotify"}, blocking=True,
                )
            except Exception:
                raise DispatchFailure("unknown", "Spotify 停止結果尚未確認；不會自動重試。") from None
            return {"ok": True, "text": "Spotify 已停止。"}
        if kind == "volume":
            result = await proxy("/speaker", {"action": "volume", "volume": event["volume"]})
            if result.get("ok") is not True:
                raise DispatchFailure("unknown", "音響音量更新結果尚未確認；不會自動重試。")
            return {"ok": True, "text": f"音響音量已設為 {event['volume']}%。"}
        if kind == "lights":
            result = await set_light(event["light"], event["on"])
            if not isinstance(result, dict) or result.get("ok") is not True:
                text = result.get("text") if isinstance(result, dict) else None
                raise DispatchFailure("unknown", text or "燈光狀態未能確認；不會自動重試。")
            return {"ok": True, "text": result.get("text") or "燈光狀態已確認。"}
        if kind == "tts":
            result = await proxy("/speak", {"text": event["text"]})
            if result.get("ok") is not True:
                raise DispatchFailure("unknown", "朗讀結果尚未確認；不會自動重試。")
            return {"ok": True, "text": "朗讀已完成。"}
        raise DispatchFailure("failed", "不支援此排程動作。")

    healthy = True
    try:
        data = _validate_loaded(await store.async_load())
        runtime = ScheduleRuntime(store, data, dispatch)
    except Exception:
        LOGGER.exception("Could not load persistent schedules; scheduler disabled")
        healthy = False
        runtime = None

    class SchedulesView(HomeAssistantView):
        url = "/api/mipod_voice/schedules"
        name = "api:mipod_voice:schedules"
        requires_auth = True

        async def get(self, request):
            if not healthy or runtime is None:
                raise web.HTTPServiceUnavailable(text="排程儲存目前無法讀取。")
            return web.json_response(await runtime.snapshot())

        async def post(self, request):
            if not healthy or runtime is None:
                raise web.HTTPServiceUnavailable(text="排程儲存目前無法使用。")
            if request.content_length is None or request.content_length > 16384:
                raise web.HTTPBadRequest(text="排程要求大小無效。")
            try:
                data = await request.json()
                if not isinstance(data, dict):
                    raise ValueError("request must be an object")
                result = await runtime.mutate(data)
            except ScheduleNotFound:
                raise web.HTTPNotFound(text="找不到指定排程。") from None
            except OverflowError:
                raise web.HTTPBadRequest(text="排程數量已達上限。") from None
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="排程內容無效，請檢查欄位與動作類型。") from None
            except Exception:
                LOGGER.exception("Could not persist schedule update")
                raise web.HTTPServiceUnavailable(text="排程尚未儲存，請稍後再試。") from None
            return web.json_response(result)

    hass.http.register_view(SchedulesView)
    if healthy and runtime is not None:
        unsubscribe = async_track_time_interval(
            hass, runtime.run_due, timedelta(seconds=TICK_SECONDS)
        )
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, lambda _event: unsubscribe())
    hass.data.setdefault(DOMAIN, {})["schedule_runtime"] = runtime
    return runtime
