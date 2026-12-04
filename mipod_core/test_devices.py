"""Acceptance tests for device CRUD against the centralized SQLite schema."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mipod_core.candidate_validation import validate_candidate
from mipod_core.devices import (
    DeviceCapacityError,
    DeviceNotFoundError,
    DeviceVersionConflictError,
    InvalidDeviceError,
    create_device,
    delete_device,
    get_device,
    list_devices,
    update_device,
)
from mipod_core.restore import restore_database
from mipod_core.schema import SCHEMA_VERSION, initialize_schema


_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=1$c2FsdA$dmVyaWZpZXI="
_TOKEN_HASH = "a" * 64


class DeviceCrudTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "devices.sqlite3"
        connection = sqlite3.connect(self.database_path)
        try:
            initialize_schema(connection)
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path, timeout=10)

    def test_persistent_create_list_get_update_delete_and_shared_schema(self) -> None:
        connection = self.connect()
        try:
            connection.execute(
                "INSERT INTO administrator (singleton_id, password_hash) VALUES (1, ?)",
                (_PASSWORD_HASH,),
            )
            connection.execute(
                "INSERT INTO sessions (token_hash, expires_at) VALUES (?, 9999999999)",
                (_TOKEN_HASH,),
            )
            connection.commit()

            created = create_device(connection, "  Cafe\u0301  ", "speaker")
            self.assertEqual(created.name, "Café")
            self.assertEqual(uuid.UUID(created.id).version, 4)
            self.assertEqual(created.version, 1)
            self.assertEqual(created.status, "unconfigured")
            self.assertIsNone(created.observation_source)
            self.assertIsNone(created.observed_at)
            self.assertEqual(created.as_dict()["id"], created.id)

            duplicate = create_device(connection, "Café", "speaker")
            self.assertNotEqual(duplicate.id, created.id)
            self.assertEqual({item.id for item in list_devices(connection)}, {created.id, duplicate.id})
            self.assertEqual(get_device(connection, created.id), created)

            updated = update_device(
                connection,
                created.id,
                expected_version=1,
                name="Desk speaker",
                device_type="other",
            )
            self.assertEqual(updated.version, 2)
            self.assertEqual(updated.name, "Desk speaker")
            self.assertEqual(updated.type, "other")
            with self.assertRaises(DeviceVersionConflictError):
                update_device(connection, created.id, expected_version=1, name="stale")
            self.assertEqual(get_device(connection, created.id), updated)

            delete_device(connection, created.id, expected_version=2)
            with self.assertRaises(DeviceNotFoundError):
                get_device(connection, created.id)
            self.assertEqual(len(list_devices(connection)), 1)

            version = connection.execute("PRAGMA user_version").fetchone()[0]
            admin = connection.execute(
                "SELECT password_hash FROM administrator WHERE singleton_id = 1"
            ).fetchone()
            sessions = connection.execute("SELECT token_hash FROM sessions").fetchall()
            self.assertEqual(version, SCHEMA_VERSION)
            self.assertEqual(admin, (_PASSWORD_HASH,))
            self.assertEqual(sessions, [(_TOKEN_HASH,)])
        finally:
            connection.close()

        reopened = self.connect()
        try:
            self.assertEqual(len(list_devices(reopened)), 1)
            self.assertEqual(list_devices(reopened)[0].name, "Café")
        finally:
            reopened.close()

    def test_validation_nfc_codepoints_forbidden_categories_and_types(self) -> None:
        connection = self.connect()
        try:
            for invalid_name in (
                "",
                "   ",
                "x" * 81,
                "bad\nname",
                "bad\u200bname",  # Cf: format character
                "bad\ud800name",  # Cs: surrogate
                "bad\u0378name",  # Cn: unassigned code point
            ):
                with self.subTest(invalid_name=repr(invalid_name)):
                    with self.assertRaises(InvalidDeviceError):
                        create_device(connection, invalid_name, "speaker")

            for invalid_type in ("Speaker", "switch", "", None):
                with self.subTest(invalid_type=invalid_type):
                    with self.assertRaises(InvalidDeviceError):
                        create_device(connection, "valid", invalid_type)  # type: ignore[arg-type]

            composed = create_device(connection, "e\u0301", "light")
            self.assertEqual(composed.name, "é")
            maximum = create_device(connection, "a" * 80, "other")
            self.assertEqual(len(maximum.name), 80)

            with self.assertRaises(InvalidDeviceError):
                update_device(connection, composed.id, 1, name=None)  # type: ignore[arg-type]
            with self.assertRaises(InvalidDeviceError):
                update_device(connection, composed.id, 1)
        finally:
            connection.close()

    def test_database_trigger_enforces_500_device_limit(self) -> None:
        connection = self.connect()
        try:
            for _ in range(500):
                create_device(connection, "Same name is allowed", "light")
            self.assertEqual(len(list_devices(connection)), 500)
            with self.assertRaises(DeviceCapacityError):
                create_device(connection, "One too many", "light")
            self.assertEqual(len(list_devices(connection)), 500)
        finally:
            connection.close()

    def test_two_connections_cannot_both_update_the_same_version(self) -> None:
        setup = self.connect()
        try:
            device = create_device(setup, "Original", "speaker")
        finally:
            setup.close()

        barrier = threading.Barrier(2)

        def attempt_update(name: str) -> str:
            connection = self.connect()
            try:
                barrier.wait(timeout=5)
                update_device(connection, device.id, expected_version=1, name=name)
                return "updated"
            except DeviceVersionConflictError:
                return "conflict"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(attempt_update, ("First", "Second")))

        self.assertCountEqual(outcomes, ["updated", "conflict"])
        final_connection = self.connect()
        try:
            final = get_device(final_connection, device.id)
            self.assertEqual(final.version, 2)
            self.assertIn(final.name, {"First", "Second"})
        finally:
            final_connection.close()

    def test_backup_candidate_restore_preserves_devices_and_clears_sessions(self) -> None:
        root = Path(self.temporary_directory.name)
        source_path = root / "source.sqlite3"
        backup_path = root / "candidate.sqlite3"
        target_path = root / "target.sqlite3"

        source = sqlite3.connect(source_path)
        initialize_schema(source)
        source_device = create_device(source, "Backup device", "light")
        source.execute(
            "INSERT INTO administrator (singleton_id, password_hash) VALUES (1, ?)",
            (_PASSWORD_HASH,),
        )
        source.execute(
            "INSERT INTO sessions (token_hash, expires_at) VALUES (?, 9999999999)",
            (_TOKEN_HASH,),
        )
        source.commit()
        candidate = sqlite3.connect(backup_path)
        try:
            source.backup(candidate)
        finally:
            candidate.close()
            source.close()

        target = sqlite3.connect(target_path)
        initialize_schema(target)
        create_device(target, "Old target device", "other")
        target.execute(
            "INSERT INTO sessions (token_hash, expires_at) VALUES (?, 9999999999)",
            ("b" * 64,),
        )
        target.commit()
        target.close()

        validation = validate_candidate(
            backup_path,
            minimum_user_version=SCHEMA_VERSION,
            maximum_user_version=SCHEMA_VERSION,
        )
        self.assertEqual(validation.integrity_check, "ok")

        restore_database(
            backup_path,
            target_path,
            minimum_user_version=SCHEMA_VERSION,
            maximum_user_version=SCHEMA_VERSION,
            core_is_stopped=True,
            exclusive_directory_control=True,
        )

        restored = sqlite3.connect(target_path)
        try:
            initialize_schema(restored)
            self.assertEqual(get_device(restored, source_device.id), source_device)
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(
                restored.execute(
                    "SELECT password_hash FROM administrator WHERE singleton_id = 1"
                ).fetchone(),
                (_PASSWORD_HASH,),
            )
        finally:
            restored.close()


if __name__ == "__main__":
    unittest.main()
