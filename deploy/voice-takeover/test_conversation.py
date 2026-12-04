"""Pure event-store regression checks; no Home Assistant dependency needed."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("conversation", Path(__file__).parent / "custom_components/mipod_voice/conversation.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class ConversationTests(unittest.TestCase):
    def event(self, identifier="turn-1", status="processing", **kwargs):
        return module.normalize_event({"id": identifier, "status": status, **kwargs})

    def test_one_turn_is_updated_and_late_partial_does_not_erase_reply(self):
        entries = module.merge_event([], self.event(heard="幫我播音樂"), "first")
        entries = module.merge_event(entries, self.event(status="complete", heard="幫我播音樂", reply="開始播放"), "last")
        entries = module.merge_event(entries, self.event(heard="幫我播"), "late")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["reply"], "開始播放")
        self.assertEqual(entries[0]["created_at"], "first")
        self.assertEqual(entries[0]["updated_at"], "last")

    def test_history_is_bounded_and_text_limits_are_unicode_safe(self):
        entries = []
        for i in range(110):
            entries = module.merge_event(entries, self.event(identifier=f"turn-{i}"), str(i))
        self.assertEqual(len(entries), 100)
        self.assertEqual(entries[0]["id"], "turn-10")
        event = self.event(heard="愛" * 1100, reply="好" * 3100)
        self.assertEqual(len(event["heard"]), 1000)
        self.assertEqual(len(event["reply"]), 3000)

    def test_rejects_invalid_events(self):
        for data in ([], {"id": "../bad", "status": "complete"}, {"id": "ok", "status": "unknown"}, {"id": "ok", "status": "complete", "heard": 7}):
            with self.assertRaises(ValueError):
                module.normalize_event(data)

    def test_load_preserves_markers_and_rejects_damaged_store(self):
        row = module.merge_event([], self.event(status="complete"), "now")[0]
        self.assertEqual(module.load_state(None), ([], set()))
        self.assertEqual(module.load_state({'entries': [row]}), ([row], set()))
        self.assertEqual(module.load_state({'entries': [row], 'deleted_ids': ['older']}), ([row], {'older'}))
        for saved in ({}, [], {'entries': None}, {'entries': [row, row]},
                      {'entries': [row], 'deleted_ids': ['turn-1']},
                      {'entries': [], 'deleted_ids': 'older'},
                      {'entries': [], 'deleted_ids': ['older', 'older']},
                      {'entries': [{'id': 'partial', 'status': 'complete'}]}):
            with self.assertRaises(ValueError): module.load_state(saved)

class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_save_does_not_change_in_memory_history(self):
        event = module.normalize_event({"id": "turn-1", "status": "complete", "reply": "測試"})
        original = []
        async def fail(data):
            raise OSError("storage unavailable")
        with self.assertRaises(OSError):
            await module.persist_event(original, event, "now", fail)
        self.assertEqual(original, [])

    async def test_success_waits_for_storage_and_retry_keeps_original_timestamp(self):
        import asyncio
        event = module.normalize_event({"id": "turn-1", "status": "complete", "reply": "測試"})
        gate = asyncio.Event()
        saved = []
        async def save(data):
            await gate.wait()
            saved.append(data)
        task = asyncio.create_task(module.persist_event([], event, "first", save))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        gate.set()
        entries = await task
        self.assertEqual(saved[0]["entries"], entries)
        again = await module.persist_event(entries, event, "retry", save)
        self.assertEqual(again, entries)


if __name__ == "__main__":
    unittest.main()
