"""Exercise scheduler persistence and timing without Home Assistant."""
import asyncio
import importlib.util
from datetime import datetime, timezone
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).parent / "custom_components/mipod_voice/schedules.py"
spec = importlib.util.spec_from_file_location("mipod_schedules_under_test", MODULE_PATH)
schedules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedules)

TAIPEI = schedules.TAIPEI
TEST_URI = "spotify:track:0123456789012345678901"


def schedule(*, kind="once", date="2026-10-24", weekdays=None, event=None, enabled=True, time="08:00"):
    return {
        "name": "早晨",
        "enabled": enabled,
        "kind": kind,
        "date": date if kind == "once" else None,
        "time": time,
        "weekdays": [] if kind == "once" else (weekdays or [6]),
        "event": event or {"type": "music_play", "uri": TEST_URI},
    }


class FakeStore:
    def __init__(self, data=None):
        self.data = data or {"schedules": [], "history": []}
        self.fail_next_save = False

    async def async_save(self, value):
        if self.fail_next_save:
            self.fail_next_save = False
            raise OSError("simulated storage failure")
        self.data = value


def iso_now(hour=8, minute=0, second=0):
    return datetime(2026, 10, 24, hour, minute, second, tzinfo=TAIPEI)


class ScheduleTimingTests(unittest.TestCase):
    def test_weekly_next_occurrence_uses_taipei_and_future_weekday(self):
        row = schedules.validate_schedule(schedule(kind="weekly", weekdays=[1, 6], time="07:30"))
        now = datetime(2026, 10, 24, 0, 0, tzinfo=timezone.utc)  # Saturday, 08:00 in Taipei.
        self.assertEqual(schedules.next_occurrence(row, now), datetime(2026, 10, 26, 7, 30, tzinfo=TAIPEI))

    def test_weekly_occurrence_tracks_grace_and_exposes_missed_due(self):
        row = schedules.validate_schedule(schedule(kind="weekly", weekdays=[6], time="08:00"))
        due = schedules.occurrence_at(row, iso_now(8, 1, 0))
        self.assertEqual(due, iso_now())
        self.assertEqual(schedules.next_occurrence(row, iso_now(8, 1, 0)), iso_now())
        self.assertEqual(schedules.occurrence_at(row, iso_now(8, 1, 1)), iso_now())
        self.assertEqual(
            schedules.next_occurrence(row, iso_now(8, 1, 1)),
            datetime(2026, 10, 31, 8, 0, tzinfo=TAIPEI),
        )


class ScheduleRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def make_runtime(self, event=None, *, kind="once", date="2026-10-24", weekdays=None, enabled=True, time="08:00", dispatch=None, store=None):
        store = store or FakeStore()
        saved = schedules.validate_schedule(schedule(
            kind=kind, date=date, weekdays=weekdays, event=event, enabled=enabled, time=time,
        ), now=iso_now(7, 0))
        saved["id"] = "11111111-1111-4111-8111-111111111111"
        store.data = {"schedules": [saved], "history": []}
        calls = []

        async def invoke(value):
            calls.append(value)
            if dispatch is not None:
                return await dispatch(value)
            return {"ok": True, "text": "done"}

        return schedules.ScheduleRuntime(store, store.data, invoke, clock=lambda: iso_now(8)), calls, store

    async def test_once_disables_and_success_is_persisted(self):
        runtime, calls, store = await self.make_runtime()
        await runtime.run_due(iso_now(second=15))
        self.assertEqual(len(calls), 1)
        self.assertFalse(runtime.data["schedules"][0]["enabled"])
        self.assertEqual(runtime.data["schedules"][0]["_last_result"]["status"], "success")
        self.assertEqual(store.data["history"][0]["status"], "success")

    async def test_restart_does_not_dispatch_claimed_weekly_occurrence_twice(self):
        runtime, calls, store = await self.make_runtime(kind="weekly", weekdays=[6])
        await runtime.run_due(iso_now(second=15))
        restored = schedules.ScheduleRuntime(store, store.data, runtime.dispatch, clock=lambda: iso_now(8))
        await restored.run_due(iso_now(second=30))
        self.assertEqual(len(calls), 1)

    async def test_restart_does_not_replay_in_flight_claim(self):
        async def interrupted(_event):
            raise asyncio.CancelledError()

        runtime, _calls, store = await self.make_runtime(kind="weekly", weekdays=[6], dispatch=interrupted)
        with self.assertRaises(asyncio.CancelledError):
            await runtime.run_due(iso_now(second=15))
        self.assertEqual(store.data["schedules"][0]["_last_occurrence"]["status"], "unknown")

        delivered = []

        async def should_not_run(event):
            delivered.append(event)
            return {"ok": True}

        restored = schedules.ScheduleRuntime(store, store.data, should_not_run, clock=lambda: iso_now(8))
        await restored.run_due(iso_now(second=30))
        self.assertEqual(delivered, [])

    async def test_occurrence_later_than_grace_is_marked_missed_without_dispatch(self):
        runtime, calls, _store = await self.make_runtime()
        await runtime.run_due(iso_now(8, 1, 1))
        self.assertEqual(calls, [])
        self.assertEqual(runtime.data["history"][0]["status"], "missed")
        self.assertFalse(runtime.data["schedules"][0]["enabled"])

    async def test_storage_failure_prevents_dispatch_and_keeps_state_unclaimed(self):
        runtime, calls, store = await self.make_runtime(kind="weekly", weekdays=[6])
        store.fail_next_save = True
        with self.assertLogs(schedules.LOGGER, level="ERROR"):
            await runtime.run_due(iso_now(second=15))
        self.assertEqual(calls, [])
        self.assertNotIn("_last_occurrence", runtime.data["schedules"][0])
        await runtime.run_due(iso_now(second=30))
        self.assertEqual(len(calls), 1)

    async def test_mutations_do_not_allow_run_now_or_unvalidated_ids(self):
        runtime, _calls, _store = await self.make_runtime()
        with self.assertRaises(ValueError):
            await runtime.mutate({"action": "run", "id": "11111111-1111-4111-8111-111111111111"})
        with self.assertRaises(ValueError):
            await runtime.mutate({"action": "delete", "id": "not-a-uuid"})

    async def test_missing_schedule_uses_specific_not_found_error(self):
        runtime, _calls, _store = await self.make_runtime()
        with self.assertRaises(schedules.ScheduleNotFound):
            await runtime.mutate({
                "action": "delete", "id": "22222222-2222-4222-8222-222222222222",
            })


class ScheduleValidationTests(unittest.TestCase):
    def test_only_fixed_action_payloads_are_accepted(self):
        good = [
            {"type": "music_play", "uri": TEST_URI},
            {"type": "music_stop"},
            {"type": "volume", "volume": 0},
            {"type": "lights", "light": "dadeng", "on": False},
            {"type": "tts", "text": "早安"},
        ]
        for event in good:
            self.assertEqual(schedules.validate_event(event)["type"], event["type"])
        bad = [
            {"type": "music_play", "uri": "https://attacker.invalid"},
            {"type": "music_stop", "entity_id": "media_player.other"},
            {"type": "volume", "volume": True},
            {"type": "lights", "light": "light.other", "on": True},
            {"type": "tts", "text": "x" * 801},
            {"type": "service", "domain": "shell_command", "service": "run"},
        ]
        for event in bad:
            with self.subTest(event=event), self.assertRaises(ValueError):
                schedules.validate_event(event)

    def test_corrupt_persisted_internal_claim_is_rejected(self):
        row = schedules.validate_schedule(schedule(), now=iso_now(7, 0))
        row["id"] = "11111111-1111-4111-8111-111111111111"
        row["_last_occurrence"] = {"key": "forged", "at": iso_now().isoformat(), "status": "unknown"}
        with self.assertRaises(ValueError):
            schedules._validate_state({"schedules": [row], "history": []})


if __name__ == "__main__":
    unittest.main()
