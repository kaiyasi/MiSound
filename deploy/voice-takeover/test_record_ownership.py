import asyncio
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('ownership', Path(__file__).parent / 'custom_components/mipod_voice/record_ownership.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_freeze_drains_then_survives_restart(self):
        saved = {}
        async def save(data):
            saved.clear()
            saved.update(data)
        gate = m.RecordOwnership('ha', save)
        entered, release = asyncio.Event(), asyncio.Event()
        async def write():
            async with gate.operation():
                entered.set()
                await release.wait()
        writing = asyncio.create_task(write())
        await entered.wait()
        freezing = asyncio.create_task(gate.freeze())
        await asyncio.sleep(0)
        self.assertFalse(freezing.done())
        self.assertEqual(saved, {})
        release.set()
        await writing
        await freezing
        gate = m.RecordOwnership(saved['state'], save, saved['freeze_id'])
        with self.assertRaises(m.RecordsFrozen):
            async with gate.operation(): self.fail('accepted a frozen write')
        await gate.resume_ha()
        async with gate.operation(): pass
        self.assertEqual(saved, {'state': 'ha'})

    async def test_failed_freeze_does_not_claim_handoff(self):
        async def fail(data): raise OSError('disk full')
        gate = m.RecordOwnership('ha', fail)
        with self.assertRaises(OSError): await gate.freeze()
        async with gate.operation(): pass
        gate = m.RecordOwnership('frozen', fail)
        with self.assertRaises(OSError): await gate.resume_ha()
        with self.assertRaises(m.RecordsFrozen):
            async with gate.operation(): pass

    async def test_cancelled_freeze_finishes_persisting_before_unlock(self):
        entered, release = asyncio.Event(), asyncio.Event()
        saved = {}
        async def save(data):
            entered.set()
            await release.wait()
            saved.update(data)
        gate = m.RecordOwnership('ha', save)
        freezing = asyncio.create_task(gate.freeze())
        await entered.wait()
        freezing.cancel()
        await asyncio.sleep(0)
        self.assertFalse(freezing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError): await freezing
        self.assertEqual(saved['state'], 'frozen')
        self.assertEqual(saved['freeze_id'], gate.freeze_id)
        with self.assertRaises(m.RecordsFrozen):
            async with gate.operation(): pass

    async def test_freeze_is_idempotent_and_new_handoff_changes_identity(self):
        async def save(data): pass
        gate = m.RecordOwnership('ha', save)
        await gate.freeze()
        first = await gate.status()
        await gate.freeze()
        self.assertEqual(await gate.status(), first)
        await gate.resume_ha()
        await gate.freeze()
        self.assertNotEqual(gate.freeze_id, first['freeze_id'])

    async def test_invalid_owner_fails_closed(self):
        with self.assertRaises(ValueError): m.RecordOwnership('core', None)


if __name__ == '__main__': unittest.main()
