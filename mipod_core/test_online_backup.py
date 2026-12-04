from __future__ import annotations

import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from .candidate_validation import validate_candidate
from .online_backup import (
    BackupDatabaseError,
    BackupDestinationExistsError,
    BackupPathError,
    create_online_backup,
)
from .restore import restore_database
from .schema import SCHEMA_VERSION, initialize_schema


def _initialized_connection(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None)
    initialize_schema(connection)
    connection.execute(
        "INSERT INTO administrator (singleton_id, password_hash) VALUES (1, ?)",
        ("$argon2id$test-password-hash",),
    )
    connection.execute(
        "INSERT INTO sessions (token_hash, expires_at) VALUES (?, ?)",
        ("a" * 64, 4_102_444_800),
    )
    return connection


def _backup_directory(parent: Path) -> Path:
    directory = parent / "protected-backups"
    directory.mkdir(mode=0o700)
    return directory


class OnlineBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._temporary_directory.name)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_backup_is_valid_session_free_and_restorable(self) -> None:
        source = _initialized_connection(self.tmp_path / "source.sqlite3")
        self.addCleanup(source.close)
        source.execute(
            "INSERT INTO devices (id, name, type) VALUES (?, ?, ?)",
            ("123e4567-e89b-42d3-a456-426614174000", "Kitchen", "speaker"),
        )
        backup_directory = _backup_directory(self.tmp_path)
        backup_path = backup_directory / "core.sqlite3"

        result = create_online_backup(source, backup_path)

        self.assertEqual(result.destination, backup_path)
        self.assertEqual(result.user_version, SCHEMA_VERSION)
        self.assertTrue(result.sessions_cleared)
        self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(backup_directory.stat().st_mode), 0o700)
        self.assertEqual(source.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)

        candidate = validate_candidate(
            backup_path,
            minimum_user_version=SCHEMA_VERSION,
            maximum_user_version=SCHEMA_VERSION,
        )
        self.assertEqual(candidate.user_version, SCHEMA_VERSION)
        snapshot = sqlite3.connect(f"file:{backup_path}?mode=ro&immutable=1", uri=True)
        try:
            self.assertEqual(snapshot.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(snapshot.execute("SELECT name FROM devices").fetchone()[0], "Kitchen")
            self.assertEqual(
                snapshot.execute("SELECT password_hash FROM administrator").fetchone()[0],
                "$argon2id$test-password-hash",
            )
        finally:
            snapshot.close()

        target_path = self.tmp_path / "restored.sqlite3"
        target = _initialized_connection(target_path)
        target.close()
        restore_result = restore_database(
            backup_path,
            target_path,
            minimum_user_version=SCHEMA_VERSION,
            maximum_user_version=SCHEMA_VERSION,
            core_is_stopped=True,
            exclusive_directory_control=True,
        )
        self.assertTrue(restore_result.sessions_cleared)
        restored = sqlite3.connect(target_path)
        try:
            self.assertEqual(restored.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(restored.execute("SELECT name FROM devices").fetchone()[0], "Kitchen")
        finally:
            restored.close()

    def test_backup_snapshot_is_consistent_during_uncommitted_writer(self) -> None:
        source = _initialized_connection(self.tmp_path / "concurrent.sqlite3")
        self.addCleanup(source.close)
        source.execute(
            "CREATE TABLE snapshot_probe (id INTEGER PRIMARY KEY, generation INTEGER NOT NULL)"
        )
        source.executemany(
            "INSERT INTO snapshot_probe (id, generation) VALUES (?, 0)",
            ((index,) for index in range(1, 2501)),
        )

        writer_started = threading.Event()
        allow_commit = threading.Event()
        writer_errors: list[BaseException] = []

        def write_uncommitted_generation() -> None:
            writer = sqlite3.connect(
                self.tmp_path / "concurrent.sqlite3", timeout=5, isolation_level=None
            )
            try:
                writer.execute("BEGIN IMMEDIATE")
                for index in range(1, 2501):
                    writer.execute(
                        "UPDATE snapshot_probe SET generation = 1 WHERE id = ?", (index,)
                    )
                    if index == 20:
                        writer_started.set()
                    if index % 50 == 0:
                        time.sleep(0.001)
                if not allow_commit.wait(10):
                    raise TimeoutError("test did not release the writer")
                writer.commit()
            except BaseException as error:
                writer_errors.append(error)
                if writer.in_transaction:
                    writer.rollback()
            finally:
                writer.close()

        writer_thread = threading.Thread(target=write_uncommitted_generation)
        writer_thread.start()
        backup_path = _backup_directory(self.tmp_path) / "concurrent.sqlite3"
        try:
            self.assertTrue(writer_started.wait(5))
            create_online_backup(source, backup_path)
        finally:
            allow_commit.set()
            writer_thread.join(10)

        self.assertFalse(writer_thread.is_alive())
        self.assertEqual(writer_errors, [])
        snapshot = sqlite3.connect(backup_path)
        try:
            minimum, maximum = snapshot.execute(
                "SELECT MIN(generation), MAX(generation) FROM snapshot_probe"
            ).fetchone()
            self.assertEqual((minimum, maximum), (0, 0))
        finally:
            snapshot.close()

        live_minimum, live_maximum = source.execute(
            "SELECT MIN(generation), MAX(generation) FROM snapshot_probe"
        ).fetchone()
        self.assertEqual((live_minimum, live_maximum), (1, 1))

    def test_existing_destination_is_never_replaced(self) -> None:
        source = _initialized_connection(self.tmp_path / "source.sqlite3")
        self.addCleanup(source.close)
        backup_directory = _backup_directory(self.tmp_path)
        backup_path = backup_directory / "existing.sqlite3"
        original = b"operator-owned backup"
        backup_path.write_bytes(original)

        with self.assertRaises(BackupDestinationExistsError):
            create_online_backup(source, backup_path)

        self.assertEqual(backup_path.read_bytes(), original)
        self.assertEqual(list(backup_directory.iterdir()), [backup_path])

    def test_invalid_destination_and_failed_backup_leave_no_temporary_files(self) -> None:
        source = sqlite3.connect(":memory:")
        self.addCleanup(source.close)
        source.execute("CREATE TABLE unrelated (value TEXT)")

        missing_directory = self.tmp_path / "not-created" / "backups"
        with self.assertRaises(BackupPathError):
            create_online_backup(source, missing_directory / "backup.sqlite3")
        self.assertFalse(missing_directory.exists())
        with self.assertRaises(BackupPathError):
            create_online_backup(source, "\x00invalid-path")

        backup_directory = _backup_directory(self.tmp_path)
        destination = backup_directory / "failed.sqlite3"
        with self.assertRaises(BackupDatabaseError):
            create_online_backup(source, destination)

        self.assertFalse(destination.exists())
        self.assertEqual(list(backup_directory.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
