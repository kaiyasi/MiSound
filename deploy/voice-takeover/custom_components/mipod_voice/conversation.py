"""Bounded, HA-authenticated transcript display. Audio is never stored here."""
import asyncio
from contextlib import AsyncExitStack
import logging
import re

_LOGGER = logging.getLogger(__name__)
ENTITY = "sensor.mipod_voice_conversations"
LIMIT = 100
STATUSES = {"processing", "speaking", "complete", "error", "interrupted"}
TERMINAL = {"complete", "error", "interrupted"}


def normalize_event(data):
    if not isinstance(data, dict):
        raise ValueError("invalid event")
    identifier, status = data.get("id"), data.get("status")
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", identifier):
        raise ValueError("invalid event id")
    if status not in STATUSES:
        raise ValueError("invalid event status")
    result = {"id": identifier, "status": status}
    for field, limit in (("heard", 1000), ("reply", 3000), ("error", 200), ("client_time", 64)):
        text = data.get(field, "")
        if not isinstance(text, str):
            raise ValueError("invalid text field")
        result[field] = text.replace("\0", "")[:limit]
    result["source"] = "test" if data.get("source") == "test" else "voice"
    return result


def merge_event(entries, event, now):
    """Updates of one turn keep a single row; late partials cannot erase a reply."""
    result = list(entries)
    for index, previous in enumerate(result):
        if previous["id"] == event["id"]:
            if all(previous.get(key) == value for key, value in event.items()):
                return result
            if previous["status"] in TERMINAL and event["status"] not in TERMINAL:
                return result
            result[index] = {**previous, **event, "updated_at": now}
            return result[-LIMIT:]
    result.append({**event, "created_at": now, "updated_at": now})
    return result[-LIMIT:]


async def persist_event(entries, event, now, save):
    """Do not acknowledge or publish an update until the owner has saved it."""
    updated = merge_event(entries, event, now)
    await save({"entries": updated})
    return updated


def load_state(saved):
    """Reject damaged history instead of overwriting it with an empty store."""
    if saved is None:
        return [], set()
    if not isinstance(saved, dict) or not isinstance(saved.get("entries"), list):
        raise ValueError("invalid conversation storage")
    removed = saved.get("deleted_ids", [])
    if (not isinstance(removed, list) or
            any(not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", identity)
                for identity in removed) or len(set(removed)) != len(removed)):
        raise ValueError("invalid conversation deletion markers")
    entries = saved["entries"][-LIMIT:]
    identifiers = set()
    for row in entries:
        event = normalize_event(row)
        if (event["id"] in identifiers or event["id"] in removed or
                any(row.get(key) != value for key, value in event.items()) or
                not isinstance(row.get("created_at"), str) or
                not isinstance(row.get("updated_at"), str)):
            raise ValueError("invalid saved conversation")
        identifiers.add(event["id"])
    return list(entries), set(removed)


async def async_register_conversations(hass, speaker_base, ownership=None):
    from aiohttp import web
    from homeassistant.components.http import HomeAssistantView
    from homeassistant.helpers.storage import Store
    from homeassistant.util import dt as dt_util

    store = Store(hass, 1, "mipod_voice_conversations")
    entries, deleted = load_state(await store.async_load())
    lock = asyncio.Lock()

    def publish():
        latest = entries[-1] if entries else {}
        hass.states.async_set(ENTITY, latest.get("updated_at", "尚無對話"), {
            "friendly_name": "小愛對話紀錄", "icon": "mdi:chat-processing",
            "entries": list(entries), "count": len(entries), "limit": LIMIT,
            "heard": latest.get("heard", ""), "reply": latest.get("reply", ""),
            "status": latest.get("status", ""), "error": latest.get("error", ""),
        })

    async def save_state(updated, removed):
        async def commit():
            nonlocal entries, deleted
            await store.async_save({"entries": updated, "deleted_ids": sorted(removed)})
            entries, deleted = updated, removed
            publish()
        if ownership is not None:
            await ownership.finish_mutation(commit())
        else:
            await commit()

    class WriteConversation(speaker_base):
        url = "/api/mipod_voice/conversation"
        name = "api:mipod_voice:conversation:write"

        async def post(self, request):
            nonlocal entries
            if not self.permitted(request):
                raise web.HTTPUnauthorized()
            if request.content_length is None or request.content_length > 32768:
                raise web.HTTPRequestEntityTooLarge(max_size=32768, actual_size=request.content_length or 0)
            try:
                event = normalize_event(await request.json())
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="invalid conversation event") from None
            async with AsyncExitStack() as stack:
                if ownership is not None:
                    await stack.enter_async_context(ownership.http_operation())
                await stack.enter_async_context(lock)
                if event["id"] not in deleted:
                    updated = merge_event(entries, event, dt_util.utcnow().isoformat())
                    await save_state(updated, deleted)
            return web.json_response({"ok": True})

    class History(HomeAssistantView):
        requires_auth = True
        url = "/api/mipod_voice/conversations"
        name = "api:mipod_voice:conversation:history"

        async def get(self, request):
            return web.json_response({"entries": list(entries), "limit": LIMIT})

        async def delete(self, request):
            nonlocal entries, deleted
            try:
                data = await request.json()
                identifier = data["id"]
                if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", identifier):
                    raise ValueError()
            except (ValueError, TypeError, KeyError):
                raise web.HTTPBadRequest() from None
            async with AsyncExitStack() as stack:
                if ownership is not None:
                    await stack.enter_async_context(ownership.http_operation())
                await stack.enter_async_context(lock)
                updated = [entry for entry in entries if entry["id"] != identifier]
                removed = deleted | {identifier}
                await save_state(updated, removed)
            return web.json_response({"ok": True})

    async def clear_conversations(call):
        nonlocal entries, deleted
        async with AsyncExitStack() as stack:
            if ownership is not None:
                await stack.enter_async_context(ownership.http_operation())
            await stack.enter_async_context(lock)
            removed = deleted | {entry["id"] for entry in entries}
            await save_state([], removed)

    class HandoffSnapshot(HomeAssistantView):
        requires_auth = True
        url = "/api/mipod_voice/conversations/snapshot"
        name = "api:mipod_voice:conversation:snapshot"

        async def get(self, request):
            if ownership is None:
                raise web.HTTPServiceUnavailable(text="ownership barrier unavailable")
            async with ownership.snapshot():
                async with lock:
                    return web.json_response({"entries": list(entries), "limit": LIMIT,
                                              "deleted_ids": sorted(deleted)},
                                             headers={"Cache-Control": "no-store"})

    hass.http.register_view(HandoffSnapshot)
    hass.services.async_register("mipod_voice", "clear_conversations", clear_conversations)
    hass.http.register_view(WriteConversation)
    hass.http.register_view(History)
    publish()

    async def recovery_snapshot():
        async with lock:
            return {"entries": list(entries), "deleted_ids": sorted(deleted)}

    async def recovery_restore(saved):
        if not isinstance(saved, dict) or len(saved.get("entries", [])) > LIMIT:
            raise ValueError("invalid recovery history")
        restored, removed = load_state(saved)
        async with lock:
            await save_state(restored, removed)

    # Only the recovery coordinator calls these, under ownership.recover().
    return {"snapshot": recovery_snapshot, "restore": recovery_restore}
