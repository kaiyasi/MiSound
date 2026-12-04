"""Run with Home Assistant installed; isolated fake state and storage only."""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('conversation_under_test', Path(__file__).parent / 'custom_components/mipod_voice/conversation.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_write_acknowledges_only_saved_history(self):
        class Store:
            fail = True
            saved = None
            def __init__(self, *args): pass
            async def async_load(self): return None
            async def async_save(self, data):
                if self.fail: raise OSError('storage unavailable')
                self.saved = data
        store = Store()
        views = {}
        published = []
        services = {}
        hass = SimpleNamespace(
            states=SimpleNamespace(async_set=lambda *args: published.append(args)),
            services=SimpleNamespace(async_register=lambda domain, name, fn: services.update({name: fn})),
            http=SimpleNamespace(register_view=lambda cls: views.update({cls.url: cls()})),
        )
        class SpeakerBase:
            def permitted(self, request): return True
        gate_spec = importlib.util.spec_from_file_location('ownership_under_test', Path(__file__).parent / 'custom_components/mipod_voice/record_ownership.py')
        gate_module = importlib.util.module_from_spec(gate_spec)
        gate_spec.loader.exec_module(gate_module)
        ownership_saved = {}
        async def save_owner(data): ownership_saved.update(data)
        gate = gate_module.RecordOwnership('ha', save_owner)
        await gate_module.register_status_view(hass, gate)
        ownership_view = views['/api/mipod_voice/records/ownership']
        self.assertTrue(ownership_view.requires_auth)
        self.assertEqual(json.loads((await ownership_view.get(None)).body), {'state': 'ha', 'freeze_id': None})
        with patch('homeassistant.helpers.storage.Store', return_value=store):
            await module.async_register_conversations(hass, SpeakerBase, gate)
        event = {'id': 'turn-1', 'status': 'complete', 'heard': '測試', 'reply': '完成'}
        class Request:
            content_length = 100
            async def json(self): return event
        writer = views['/api/mipod_voice/conversation']
        reader = views['/api/mipod_voice/conversations']
        with self.assertRaises(OSError): await writer.post(Request())
        self.assertEqual(json.loads((await reader.get(None)).body)['entries'], [])
        self.assertEqual(len(published), 1)
        store.fail = False
        response = await writer.post(Request())
        self.assertEqual(response.status, 200)
        history = json.loads((await reader.get(None)).body)
        self.assertEqual(store.saved, {'entries': history['entries'], 'deleted_ids': []})
        self.assertEqual(len(history['entries']), 1)
        await writer.post(Request())
        self.assertEqual(json.loads((await reader.get(None)).body), history)
        store.fail = True
        with self.assertRaises(OSError): await reader.delete(Request())
        self.assertEqual(json.loads((await reader.get(None)).body), history)
        store.fail = False
        await reader.delete(Request())
        await writer.post(Request())
        self.assertEqual(json.loads((await reader.get(None)).body)['entries'], [])
        self.assertEqual(store.saved['deleted_ids'], ['turn-1'])
        event['id'] = 'turn-2'
        await writer.post(Request())
        store.fail = True
        with self.assertRaises(OSError): await services['clear_conversations'](None)
        self.assertEqual(len(json.loads((await reader.get(None)).body)['entries']), 1)
        store.fail = False
        await services['clear_conversations'](None)
        await writer.post(Request())
        self.assertEqual(json.loads((await reader.get(None)).body)['entries'], [])
        # Persisted deletion markers survive registration after restart.
        async def reload(): return store.saved
        store.async_load = reload
        with patch('homeassistant.helpers.storage.Store', return_value=store):
            await module.async_register_conversations(hass, SpeakerBase, gate)
        await views['/api/mipod_voice/conversation'].post(Request())
        self.assertEqual(json.loads((await views['/api/mipod_voice/conversations'].get(None)).body)['entries'], [])

        from aiohttp import web
        snapshot = views['/api/mipod_voice/conversations/snapshot']
        with self.assertRaises(web.HTTPConflict): await snapshot.get(None)
        # Cancellation during each storage mutation must not leave memory behind disk.
        writer = views['/api/mipod_voice/conversation']
        reader = views['/api/mipod_voice/conversations']
        original_save = store.async_save
        for index, kind in enumerate(('write', 'delete', 'clear')):
            event['id'] = f'cancelled-{index}'
            if kind != 'write': await writer.post(Request())
            entered, release = asyncio.Event(), asyncio.Event()
            async def delayed_save(data):
                entered.set()
                await release.wait()
                await original_save(data)
            store.async_save = delayed_save
            operation = (writer.post(Request()) if kind == 'write' else
                         reader.delete(Request()) if kind == 'delete' else
                         services['clear_conversations'](None))
            task = asyncio.create_task(operation)
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError): await task
            self.assertEqual(json.loads((await reader.get(None)).body)['entries'], store.saved['entries'])
            store.async_save = original_save
        await gate.freeze()
        frozen_snapshot = json.loads((await snapshot.get(None)).body)
        self.assertEqual(frozen_snapshot, {**store.saved, 'limit': 100})
        for operation in (
            views['/api/mipod_voice/conversation'].post(Request()),
            views['/api/mipod_voice/conversations'].delete(Request()),
            services['clear_conversations'](None),
        ):
            with self.assertRaises(web.HTTPServiceUnavailable): await operation
        self.assertEqual(ownership_saved, {'state': 'frozen', 'freeze_id': gate.freeze_id})
        self.assertEqual(json.loads((await ownership_view.get(None)).body), ownership_saved)


if __name__ == '__main__': unittest.main()
