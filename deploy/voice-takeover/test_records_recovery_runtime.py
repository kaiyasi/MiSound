"""HA-installed service registration and real conversation closure recovery."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_records_recovery import RecoveryTests, Store, m, FREEZE, RECOVERY


class RuntimeTests(RecoveryTests):
    async def test_registered_services_restore_actual_conversation_store(self):
        views, services, published = {}, {}, []
        hass = self.recovery.hass
        hass.http = SimpleNamespace(register_view=lambda cls: views.update({cls.url: cls()}))
        hass.services = SimpleNamespace(async_register=lambda domain, name, fn: services.update({name: fn}))
        hass.states = SimpleNamespace(async_set=lambda *args: published.append(args))
        hass.config = SimpleNamespace(path=lambda name: str(self.root))
        conversation_store = Store()
        class SpeakerBase:
            def permitted(self, request): return True
        from recovery_test_components.conversation import async_register_conversations
        with patch('homeassistant.helpers.storage.Store', return_value=conversation_store):
            callbacks = await async_register_conversations(hass, SpeakerBase, self.gate)
        with patch('homeassistant.helpers.storage.Store', return_value=self.receipts):
            await m.register_records_recovery(hass, self.gate, self.ledger, callbacks)
        call = SimpleNamespace(data={'recovery_id': RECOVERY, 'freeze_id': FREEZE})
        await services['restore_records'](call)
        self.assertEqual(self.gate.state, 'frozen')
        self.assertEqual(conversation_store.value['deleted_ids'], ['removed-turn'])
        history = json.loads((await views['/api/mipod_voice/conversations'].get(None)).body)
        self.assertEqual(history['entries'][0]['id'], 'core-turn')
        await services['resume_recovered_records'](call)
        self.assertEqual(self.gate.state, 'ha')
        # The queued event deleted while Core owned records cannot reappear.
        class Request:
            content_length = 100
            async def json(self):
                return {'id': 'removed-turn', 'status': 'complete', 'reply': 'late'}
        await views['/api/mipod_voice/conversation'].post(Request())
        history = json.loads((await views['/api/mipod_voice/conversations'].get(None)).body)
        self.assertEqual(len(history['entries']), 1)
        with self.assertRaises(ValueError):
            await services['restore_records'](SimpleNamespace(data={**call.data, 'path': '/tmp'}))


if __name__ == '__main__': unittest.main()
