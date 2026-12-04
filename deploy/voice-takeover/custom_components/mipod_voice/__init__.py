"""Limited speaker gateway: ASR, fixed lights, search and transcript writes."""
import asyncio
import hmac
import json
from pathlib import Path
from urllib.parse import urlsplit
from aiohttp import web, ClientTimeout, ClientError
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.aiohttp_client import async_get_clientsession

DOMAIN = "mipod_voice"


async def async_set_light(hass, slug, target, dry_run=False):
    """Run the existing allow-listed light script under its shared lock."""
    locks = hass.data.get(DOMAIN, {}).get("light_locks", {})
    if slug not in ("dadeng", "xuanguan") or type(target) is not bool or slug not in locks:
        return {"ok": False, "text": "unsupported light command"}, 400
    light = "light.mipod_" + slug
    control = "mipod_" + slug + "_control"
    if locks[slug].locked():
        return {"ok": False, "text": "這盞燈正在處理上一個指令，請稍後再試。"}, 409
    async with locks[slug]:
        if dry_run:
            found = hass.states.get(light)
            return {"ok": found is not None and hass.services.has_service("script", control), "dry_run": True}, 200
        running = hass.states.get("script." + control)
        if running and running.state == "on":
            return {"ok": False, "text": "這盞燈正在處理上一個指令，請稍後再試。"}, 409
        try:
            await hass.services.async_call("script", control, {"target_on": target}, blocking=True)
        except Exception:
            return {"ok": False, "text": "燈光控制失敗，請查看 HA 的狀態與通知。"}, 409
        uncertain = hass.states.get("input_boolean.mipod_" + slug + "_uncertain")
        inferred = hass.states.get("input_boolean.mipod_" + slug + "_assumed_on")
        wanted = "on" if target else "off"
        ok = bool(uncertain and uncertain.state == "off" and inferred and inferred.state == wanted)
        name = "大燈" if slug == "dadeng" else "玄關燈"
        text = name + ("已設為開啟。" if target else "已設為關閉。") if ok else "無法確認燈光狀態，請先在 HA 校正。"
        return {"ok": ok, "text": text}, 200 if ok else 409


async def async_calibrate_light(hass, slug, observed_on):
    """Record the user's observed state without sending a light pulse."""
    locks = hass.data.get(DOMAIN, {}).get("light_locks", {})
    if slug not in ("dadeng", "xuanguan") or type(observed_on) is not bool or slug not in locks:
        return {"ok": False}, 400
    if locks[slug].locked():
        return {"ok": False}, 409
    async with locks[slug]:
        running = hass.states.get("script.mipod_" + slug + "_control")
        pulse_id = {"dadeng": "switch.poyde_tdq3_bbae_switch", "xuanguan": "switch.poyde_tdq3_bf63_switch"}[slug]
        pulse = hass.states.get(pulse_id)
        if not running or running.state != "off" or not pulse or pulse.state != "off":
            return {"ok": False}, 409
        pulse_changed_at = pulse.last_changed
        service = "mipod_" + slug + "_control"
        wanted = "on" if observed_on else "off"
        if not hass.services.has_service("script", service):
            return {"ok": False}, 503
        failed = False
        try:
            response = await hass.services.async_call(
                "script", service, {"_mipod_calibration": wanted},
                blocking=True, return_response=True)
        except Exception:
            response = None
            failed = True
        uncertain = hass.states.get("input_boolean.mipod_" + slug + "_uncertain")
        assumed = hass.states.get("input_boolean.mipod_" + slug + "_assumed_on")
        pulse = hass.states.get(pulse_id)
        if not pulse or pulse.state != "off" or pulse.last_changed != pulse_changed_at:
            # The normal external-signal automation ignores transitions while the
            # control script is running. Restore the conservative state ourselves.
            try:
                await hass.services.async_call(
                    "input_boolean", "turn_on",
                    {"entity_id": "input_boolean.mipod_" + slug + "_uncertain"}, blocking=True)
            except Exception:
                return {"ok": False}, 503
            return {"ok": False}, 409
        if failed:
            return {"ok": False}, 503
        ok = bool(response == {"calibrated": wanted} and pulse and pulse.state == "off"
                  and uncertain and uncertain.state == "off" and assumed and assumed.state == wanted)
        return {"ok": ok}, 200 if ok else 409


async def async_setup(hass, config):
    settings = await hass.async_add_executor_job(
        lambda: json.loads(Path(hass.config.path("mipod_voice_secret.json")).read_text()))
    token = settings["token"]
    asr_url = settings["asr_url"]
    domain_data = hass.data.setdefault(DOMAIN, {})
    locks = domain_data.setdefault("light_locks", {name: asyncio.Lock() for name in ("dadeng", "xuanguan")})

    class Base(HomeAssistantView):
        requires_auth = False

        def permitted(self, request):
            return hmac.compare_digest(request.headers.get("Authorization", ""), "Bearer " + token)

    class Transcribe(Base):
        url = "/api/mipod_voice/v1/audio/transcriptions"
        name = "api:mipod_voice:asr"

        async def post(self, request):
            if not self.permitted(request):
                raise web.HTTPUnauthorized()
            if request.content_length is None or request.content_length > 2_100_000:
                raise web.HTTPRequestEntityTooLarge(max_size=2_100_000, actual_size=request.content_length or 0)
            data = await request.read()
            urls = [asr_url]
            fallback = settings.get("asr_fallback_url")
            if fallback and fallback != asr_url:
                urls.append(fallback)
            saw_empty = False
            for index, url in enumerate(urls):
                try:
                    async with async_get_clientsession(hass).post(
                        url + "/audio/transcriptions", data=data,
                        headers={"Content-Type": request.headers.get("Content-Type", "")},
                        timeout=ClientTimeout(total=8 if index == 0 and len(urls) > 1 else 60)) as response:
                        if response.status != 200:
                            continue
                        result = await response.json()
                        text = result.get("text")
                        if not isinstance(text, str):
                            continue
                        # Empty/punctuation-only primary results should reach the independent
                        # recognizer instead of immediately ending the speaker session.
                        if not any(c.isalnum() for c in text):
                            saw_empty = True
                            continue
                        return web.json_response({"text": text.strip()})
                except (TimeoutError, OSError, ClientError, ValueError, KeyError):
                    continue
            # A successful empty transcript means silence, not a service outage.
            if saw_empty:
                return web.json_response({"text": ""})
            raise web.HTTPServiceUnavailable(text="ASR unavailable")

    class Control(Base):
        url = "/api/mipod_voice/control"
        name = "api:mipod_voice:control"

        async def post(self, request):
            if not self.permitted(request):
                raise web.HTTPUnauthorized()
            try:
                data = await request.json()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest() from None
            if not isinstance(data, dict):
                raise web.HTTPBadRequest(text="unsupported light command")
            slug, target = data.get("light"), data.get("on")
            if slug not in locks or type(target) is not bool:
                raise web.HTTPBadRequest(text="unsupported light command")
            result, status = await async_set_light(hass, slug, target, data.get("dry_run") is True)
            return web.json_response(result, status=status)

    class Calibrate(Base):
        url = "/api/mipod_voice/light_calibration"
        name = "api:mipod_voice:light_calibration"

        async def post(self, request):
            if not self.permitted(request):
                raise web.HTTPUnauthorized()
            try:
                data = await request.json()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest() from None
            if not isinstance(data, dict) or set(data) != {"light", "on"}:
                raise web.HTTPBadRequest()
            result, status = await async_calibrate_light(hass, data["light"], data["on"])
            return web.json_response(result, status=status)

    class Search(Base):
        url = "/api/mipod_voice/search"
        name = "api:mipod_voice:search"

        async def post(self, request):
            if not self.permitted(request):
                raise web.HTTPUnauthorized()
            try:
                data = await request.json()
                if not isinstance(data, dict):
                    raise ValueError()
                query = str(data.get("query", "")).strip()
                count = max(1, min(5, int(data.get("max_results", 3))))
                if not query or len(query) > 300:
                    raise ValueError()
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="invalid search request") from None
            params = {"q": query, "format": "json", "language": "zh-TW",
                      "categories": "news" if data.get("topic") == "news" else "general"}
            if data.get("time_range") in ("day", "week", "month", "year"):
                params["time_range"] = data["time_range"]
            search_url = settings.get("search_url")
            if not search_url:
                raise web.HTTPServiceUnavailable(text="search not configured")
            try:
                async with async_get_clientsession(hass).get(
                    search_url + "/search", params=params,
                    timeout=ClientTimeout(total=14)) as response:
                    if response.status != 200:
                        raise web.HTTPServiceUnavailable(text="search unavailable")
                    result = await response.json()
            except (TimeoutError, OSError, ClientError, ValueError):
                raise web.HTTPServiceUnavailable(text="search unavailable") from None
            results = []
            for item in result.get("results", []):
                url = str(item.get("url", ""))
                if urlsplit(url).scheme not in ("https", "http"):
                    continue
                results.append({"title": str(item.get("title", ""))[:200], "url": url,
                                "content": str(item.get("content", ""))[:800],
                                "score": item.get("score"),
                                "published_date": item.get("publishedDate"),
                                "engines": item.get("engines", [])})
                if len(results) >= count:
                    break
            if not results:
                raise web.HTTPServiceUnavailable(text="no search results; do not invent current facts")
            return web.json_response({"query": query, "answer": "", "results": results})

    from .intelligence import async_register_intelligence
    await async_register_intelligence(hass,settings)

    from .web_chat import async_register_web_chat
    await async_register_web_chat(hass, settings)

    from homeassistant.helpers.storage import Store
    from .record_ownership import RecordOwnership, register_status_view
    ownership_store = Store(hass, 1, "mipod_records_ownership")
    # A malformed or unreadable record must fail setup rather than enable HA writes.
    ownership_saved = await ownership_store.async_load()
    if ownership_saved is not None and (not isinstance(ownership_saved, dict) or
                                       set(ownership_saved) not in ({"state"}, {"state", "freeze_id"})):
        raise ValueError("invalid records ownership storage")
    ownership = RecordOwnership(
        ownership_saved["state"] if ownership_saved is not None else "ha",
        ownership_store.async_save,
        freeze_id=ownership_saved.get("freeze_id") if ownership_saved else None,
    )
    await register_status_view(hass, ownership)

    async def freeze_records(call):
        await ownership.freeze()

    hass.services.async_register("mipod_voice", "freeze_records", freeze_records)

    from .ledger import async_register_ledger
    ledger_store = await async_register_ledger(hass, Base, ownership)

    from .conversation import async_register_conversations
    conversation_recovery = await async_register_conversations(hass, Base, ownership)

    from .records_recovery import register_records_recovery
    await register_records_recovery(hass, ownership, ledger_store, conversation_recovery)

    from .schedules import async_register_schedules

    async def schedule_set_light(slug, target):
        result, _status = await async_set_light(hass, slug, target)
        return result

    await async_register_schedules(hass, settings, schedule_set_light)

    if settings.get("spotify_url") and settings.get("spotify_token"):
        from homeassistant.helpers import discovery
        domain_data["spotify_settings"] = settings
        from .alarms import async_register_alarms
        await async_register_alarms(hass, settings)
        hass.async_create_task(discovery.async_load_platform(hass,"media_player",DOMAIN,{},config))

    hass.http.register_view(Transcribe)
    hass.http.register_view(Control)
    hass.http.register_view(Calibrate)
    hass.http.register_view(Search)
    return True
