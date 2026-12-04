"""Isolated HA handlers: cancellation must not release an active SQL write."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

root = Path(__file__).parent / 'custom_components/mipod_voice'
package = ModuleType('handoff_test_package')
package.__path__ = [str(root)]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location('handoff_test_package.ledger', root / 'ledger.py')
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)
spec = importlib.util.spec_from_file_location('ownership_test', root / 'record_ownership.py')
ownership = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ownership)


class LedgerHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_request_drains_before_freeze(self):
        from aiohttp import web
        views, saved = {}, {}
        async def save(data): saved.update(data)
        gate = ownership.RecordOwnership('ha', save)
        started, release = asyncio.Event(), asyncio.Event()
        async def delayed_sql():
            started.set()
            await release.wait()
            return {'ok': True}
        def executor(fn, *args):
            future = asyncio.get_running_loop().create_future()
            future.set_result(SimpleNamespace(execute=lambda *args: None, backup_bytes=lambda: b'SQLite snapshot'))
            return future
        hass = SimpleNamespace(
            async_add_executor_job=executor,
            config=SimpleNamespace(path=lambda value: value),
            http=SimpleNamespace(register_view=lambda cls: views.update({cls.url: cls()})),
            bus=SimpleNamespace(async_fire=lambda *args: None),
        )
        class Base:
            def permitted(self, request): return True
        with patch.object(ledger, 'LedgerStore'):
            await ledger.async_register_ledger(hass, Base, gate)
        snapshot = views['/api/mipod_voice/ledger/snapshot']
        with self.assertRaises(web.HTTPConflict): await snapshot.get(None)
        sql = asyncio.create_task(delayed_sql())
        hass.async_add_executor_job = lambda *args: sql
        class Request:
            content_length = 100
            async def json(self): return {'action': 'confirm'}
        request = asyncio.create_task(views['/api/mipod_voice/ledger/voice'].post(Request()))
        await started.wait()
        await asyncio.sleep(0)
        request.cancel()
        await asyncio.sleep(0)
        freezing = asyncio.create_task(gate.freeze())
        await asyncio.sleep(0)
        self.assertFalse(freezing.done())
        self.assertFalse(sql.cancelled())
        self.assertEqual(saved, {})
        release.set()
        with self.assertRaises(asyncio.CancelledError): await request
        await freezing
        for url in ('/api/mipod_voice/ledger', '/api/mipod_voice/ledger/voice'):
            with self.assertRaises(web.HTTPServiceUnavailable): await views[url].post(Request())
        self.assertEqual(saved, {'state': 'frozen', 'freeze_id': gate.freeze_id})
        def snapshot_executor(fn, *args):
            future = asyncio.get_running_loop().create_future()
            future.set_result(fn(*args))
            return future
        hass.async_add_executor_job = snapshot_executor
        exported = await snapshot.get(None)
        self.assertEqual(exported.body, b'SQLite snapshot')
        self.assertEqual(exported.headers['Cache-Control'], 'no-store')


if __name__ == '__main__': unittest.main()
