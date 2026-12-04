"""Exercise the authenticated HA schedule route and its dispatch boundary."""
from __future__ import annotations

import ast
import asyncio
import copy
import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo


ROOT = Path(__file__).parent
SCHEDULES_PATH = ROOT / "custom_components/mipod_voice/schedules.py"
COMPONENT_PATH = ROOT / "custom_components/mipod_voice/__init__.py"
TAIPEI = ZoneInfo("Asia/Taipei")


def load_schedules_module():
    spec = importlib.util.spec_from_file_location("mipod_schedules_under_test", SCHEDULES_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


schedules = load_schedules_module()


class FakeHTTPError(Exception):
    def __init__(self, text=""):
        super().__init__(text)
        self.text = text


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def raise_for_status(self):
        return None

    async def json(self):
        return copy.deepcopy(self.payload)


class FakeSession:
    def __init__(self):
        self.posts = []
        self.responses = {}

    def post(self, url, **kwargs):
        self.posts.append((url, copy.deepcopy(kwargs.get("json"))))
        suffix = "/" + url.rstrip("/").rsplit("/", 1)[-1]
        return FakeResponse(self.responses.get(suffix, {"ok": True}))


class FakeStore:
    def __init__(self, data=None):
        self.data = copy.deepcopy(data)
        self.saves = []

    async def async_load(self):
        return copy.deepcopy(self.data)

    async def async_save(self, data):
        self.data = copy.deepcopy(data)
        self.saves.append(copy.deepcopy(data))


class FakeRequest:
    def __init__(self, data):
        self.data = data
        self.content_length = 512

    async def json(self):
        return copy.deepcopy(self.data)


class FakeStates:
    def __init__(self):
        self.values = {}

    def get(self, entity_id):
        return self.values.get(entity_id)


class FakeServices:
    def __init__(self):
        self.calls = []
        self.available = {("media_player", "play_media"), ("media_player", "media_stop"), ("script", "mipod_dadeng_control")}

    def has_service(self, domain, service):
        return (domain, service) in self.available

    async def async_call(self, domain, service, data, blocking=False, return_response=False):
        self.calls.append((domain, service, copy.deepcopy(data), blocking))
        if return_response:
            return self.response


class FakeHass:
    def __init__(self):
        self.data = {}
        self.views = []
        self.tasks = []
        self.interval_callbacks = []
        self.stop_listeners = []
        self.session = FakeSession()
        self.states = FakeStates()
        self.services = FakeServices()
        self.http = types.SimpleNamespace(register_view=self.views.append)
        self.bus = types.SimpleNamespace(async_listen_once=self._listen_once)

    def _listen_once(self, event, callback):
        self.stop_listeners.append((event, callback))

    def async_create_task(self, coroutine):
        self.tasks.append(coroutine)


class ScheduleIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_calibration_is_serialized_and_never_sends_a_pulse(self):
        tree = ast.parse(COMPONENT_PATH.read_text())
        helper = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'async_calibrate_light')
        scope = {'DOMAIN': 'mipod_voice'}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[helper], type_ignores=[])), str(COMPONENT_PATH), 'exec'), scope)
        hass = FakeHass()
        lock = asyncio.Lock()
        hass.data['mipod_voice'] = {'light_locks': {'dadeng': lock}}
        hass.services.response = {'calibrated': 'on'}
        hass.states.values.update({
            'script.mipod_dadeng_control': types.SimpleNamespace(state='off'),
            'switch.poyde_tdq3_bbae_switch': types.SimpleNamespace(state='off', last_changed=1),
            'input_boolean.mipod_dadeng_uncertain': types.SimpleNamespace(state='off'),
            'input_boolean.mipod_dadeng_assumed_on': types.SimpleNamespace(state='on'),
        })
        calibrate = scope['async_calibrate_light']
        self.assertEqual(await calibrate(hass, 'dadeng', True), ({'ok': True}, 200))
        self.assertEqual(hass.services.calls, [('script', 'mipod_dadeng_control', {'_mipod_calibration': 'on'}, True)])
        hass.services.response = {}
        self.assertEqual((await calibrate(hass, 'dadeng', True))[1], 409)
        async with lock:
            self.assertEqual((await calibrate(hass, 'dadeng', True))[1], 409)
        hass.states.values['script.mipod_dadeng_control'].state = 'on'
        self.assertEqual((await calibrate(hass, 'dadeng', True))[1], 409)
        hass.states.values['script.mipod_dadeng_control'].state = 'off'
        hass.states.values['switch.poyde_tdq3_bbae_switch'].state = 'on'
        self.assertEqual((await calibrate(hass, 'dadeng', True))[1], 409)
        self.assertEqual((await calibrate(hass, 'dadeng', 1))[1], 400)
        self.assertEqual(len(hass.services.calls), 2)

    async def test_calibration_restores_uncertainty_after_external_pulse(self):
        tree = ast.parse(COMPONENT_PATH.read_text())
        helper = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'async_calibrate_light')
        scope = {'DOMAIN': 'mipod_voice'}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[helper], type_ignores=[])), str(COMPONENT_PATH), 'exec'), scope)
        hass = FakeHass()
        hass.data['mipod_voice'] = {'light_locks': {'dadeng': asyncio.Lock()}}
        pulse = types.SimpleNamespace(state='off', last_changed=1)
        hass.states.values.update({
            'script.mipod_dadeng_control': types.SimpleNamespace(state='off'),
            'switch.poyde_tdq3_bbae_switch': pulse,
            'input_boolean.mipod_dadeng_uncertain': types.SimpleNamespace(state='off'),
            'input_boolean.mipod_dadeng_assumed_on': types.SimpleNamespace(state='on'),
        })
        async def call(domain, service, data, blocking=False, return_response=False):
            hass.services.calls.append((domain, service, data, blocking))
            if domain == 'script':
                pulse.last_changed = 2  # An on/off cycle occurred during calibration.
                return {'calibrated': 'on'}
        hass.services.async_call = call
        self.assertEqual(await scope['async_calibrate_light'](hass, 'dadeng', True), ({'ok': False}, 409))
        self.assertEqual(hass.services.calls[-1], ('input_boolean', 'turn_on',
                         {'entity_id': 'input_boolean.mipod_dadeng_uncertain'}, True))

    def setUp(self):
        self.hass = FakeHass()
        self.store = FakeStore()
        self._install_ha_imports()

    def _install_ha_imports(self):
        def module(name, **attrs):
            result = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(result, key, value)
            return result

        class HomeAssistantView:
            pass

        self.web = types.SimpleNamespace(
            json_response=lambda data, status=200: types.SimpleNamespace(data=data, status=status),
            HTTPBadRequest=FakeHTTPError,
            HTTPNotFound=FakeHTTPError,
            HTTPServiceUnavailable=FakeHTTPError,
        )
        aiohttp = module("aiohttp", ClientTimeout=lambda **kwargs: kwargs, web=self.web)
        ha_root = module("homeassistant")
        ha_components = module("homeassistant.components")
        ha_helpers = module("homeassistant.helpers")
        http = module("homeassistant.components.http", HomeAssistantView=HomeAssistantView)
        const = module("homeassistant.const", EVENT_HOMEASSISTANT_STOP="homeassistant_stop")
        aiohttp_client = module("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: hass.session)
        event = module(
            "homeassistant.helpers.event",
            async_track_time_interval=lambda hass, callback, interval: hass.interval_callbacks.append(callback) or (lambda: None),
        )
        storage = module("homeassistant.helpers.storage", Store=lambda hass, version, key: self.store)
        modules = {
            "aiohttp": aiohttp,
            "homeassistant": ha_root,
            "homeassistant.components": ha_components,
            "homeassistant.components.http": http,
            "homeassistant.const": const,
            "homeassistant.helpers": ha_helpers,
            "homeassistant.helpers.aiohttp_client": aiohttp_client,
            "homeassistant.helpers.event": event,
            "homeassistant.helpers.storage": storage,
        }
        self.modules_patch = patch.dict(sys.modules, modules)
        self.modules_patch.start()
        self.addCleanup(self.modules_patch.stop)

    async def register(self, settings=None, set_light=None):
        if set_light is None:
            async def set_light(_slug, _on):
                return {"ok": True, "text": "燈光狀態已確認。"}

        runtime = await schedules.async_register_schedules(self.hass, settings or {}, set_light)
        for task in self.hass.tasks:
            await task
        self.hass.tasks.clear()
        return runtime, self.hass.views[-1]()

    async def add_due_once(self, view, event):
        due = (datetime.now(TAIPEI) + timedelta(minutes=2)).replace(second=0, microsecond=0)
        schedule = {
            "name": "integration test",
            "enabled": True,
            "kind": "once",
            "date": due.date().isoformat(),
            "time": due.strftime("%H:%M"),
            "weekdays": [],
            "event": event,
        }
        response = await view.post(FakeRequest({"action": "upsert", "schedule": schedule}))
        row = response.data["schedules"][0]
        await self.hass.data["mipod_voice"]["schedule_runtime"].run_due(now=due + timedelta(seconds=5))
        return row

    async def test_authenticated_route_and_unsupported_event(self):
        _runtime, view = await self.register()
        self.assertTrue(view.requires_auth)
        snapshot = await view.get(None)
        self.assertEqual(snapshot.data["timezone"], "Asia/Taipei")
        self.assertEqual(snapshot.data["schedules"], [])

        due = datetime.now(TAIPEI) + timedelta(minutes=2)
        body = {
            "action": "upsert",
            "schedule": {
                "name": "bad event",
                "enabled": True,
                "kind": "once",
                "date": due.date().isoformat(),
                "time": due.strftime("%H:%M"),
                "weekdays": [],
                "event": {"type": "shell", "command": "echo unsafe"},
            },
        }
        with self.assertRaises(FakeHTTPError):
            await view.post(FakeRequest(body))

    async def test_audio_schedule_is_blocked_while_alarm_active(self):
        self.hass.session.responses["/alarms"] = {"ok": True, "active": {"id": "alarm-1"}}
        _runtime, view = await self.register({"spotify_url": "http://bridge", "spotify_token": "test-token"})
        await self.add_due_once(view, {"type": "volume", "volume": 35})

        self.assertEqual([path for path, _payload in self.hass.session.posts], ["http://bridge/alarms"])
        self.assertEqual(self.hass.services.calls, [])
        history = self.hass.data["mipod_voice"]["schedule_runtime"].data["history"]
        self.assertEqual(history[-1]["status"], "failed")
        self.assertIn("鬧鐘正在執行", history[-1]["text"])

    async def test_audio_schedule_fails_closed_without_bridge(self):
        _runtime, view = await self.register()
        await self.add_due_once(view, {"type": "tts", "text": "早安"})

        self.assertEqual(self.hass.session.posts, [])
        history = self.hass.data["mipod_voice"]["schedule_runtime"].data["history"]
        self.assertEqual(history[-1]["status"], "failed")
        self.assertIn("無法確認小愛鬧鐘狀態", history[-1]["text"])

    async def test_light_schedule_uses_component_shared_helper(self):
        tree = ast.parse(COMPONENT_PATH.read_text())
        helper_node = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_set_light"
        )
        setup_node = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup"
        )
        callback_node = next(
            node for node in setup_node.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "schedule_set_light"
        )
        factory = ast.FunctionDef(
            name="make_callback",
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg="hass"), ast.arg(arg="async_set_light")],
                kwonlyargs=[], kw_defaults=[], defaults=[],
            ),
            body=[callback_node, ast.Return(ast.Name(id="schedule_set_light", ctx=ast.Load()))],
            decorator_list=[],
        )
        extracted = ast.Module(body=[helper_node, factory], type_ignores=[])
        scope = {"asyncio": asyncio, "DOMAIN": "mipod_voice"}
        exec(compile(ast.fix_missing_locations(extracted), str(COMPONENT_PATH), "exec"), scope)

        self.hass.data["mipod_voice"] = {
            "light_locks": {"dadeng": asyncio.Lock(), "xuanguan": asyncio.Lock()}
        }
        self.hass.states.values.update({
            "input_boolean.mipod_dadeng_uncertain": types.SimpleNamespace(state="off"),
            "input_boolean.mipod_dadeng_assumed_on": types.SimpleNamespace(state="on"),
        })
        callback = scope["make_callback"](self.hass, scope["async_set_light"])
        _runtime, view = await self.register(set_light=callback)
        await self.add_due_once(view, {"type": "lights", "light": "dadeng", "on": True})

        self.assertEqual(
            self.hass.services.calls,
            [("script", "mipod_dadeng_control", {"target_on": True}, True)],
        )
        history = self.hass.data["mipod_voice"]["schedule_runtime"].data["history"]
        self.assertEqual(history[-1]["status"], "success")
        self.assertEqual(history[-1]["text"], "大燈已設為開啟。")


if __name__ == "__main__":
    unittest.main()
