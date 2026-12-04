"""Standard-library acceptance tests for standalone SQLite restoration."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mipod_core import restore
from mipod_core.candidate_validation import (
    CandidateCorruptDatabaseError,
    CandidateSidecarError,
    CandidateUnsupportedSchemaVersionError,
)


SUPPORTED_VERSION = 1


def create_database(path: Path, *, value: str = "source", sessions: int = 1) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE payload (value TEXT NOT NULL)")
        connection.execute("INSERT INTO payload(value) VALUES (?)", (value,))
        connection.execute("CREATE TABLE sessions (token_hash TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO sessions(token_hash) VALUES (?)",
            ((f"session-{number}",) for number in range(sessions)),
        )
        connection.execute(f"PRAGMA user_version={SUPPORTED_VERSION}")
        connection.commit()
    finally:
        connection.close()


class RestoreDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary_directory.name)
        self.source = self.directory / "backup.sqlite"
        self.target = self.directory / "current.sqlite"
        create_database(self.source)
        create_database(self.target, value="original", sessions=2)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def restore(self, source: Path | None = None) -> restore.RestoreResult:
        return restore.restore_database(
            source or self.source,
            self.target,
            minimum_user_version=SUPPORTED_VERSION,
            maximum_user_version=SUPPORTED_VERSION,
            core_is_stopped=True,
            exclusive_directory_control=True,
        )

    @staticmethod
    def value(path: Path) -> str:
        connection = sqlite3.connect(path)
        try:
            return connection.execute("SELECT value FROM payload").fetchone()[0]
        finally:
            connection.close()

    @staticmethod
    def session_count(path: Path) -> int:
        connection = sqlite3.connect(path)
        try:
            return connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        finally:
            connection.close()

    def test_success_copies_database_clears_sessions_and_sets_private_mode(self) -> None:
        result = self.restore()

        self.assertEqual(result.user_version, SUPPORTED_VERSION)
        self.assertTrue(result.sessions_cleared)
        self.assertEqual(self.value(self.target), "source")
        self.assertEqual(self.session_count(self.target), 0)
        self.assertEqual(os.stat(self.target).st_mode & 0o777, 0o600)
        self.assertEqual(self.value(self.source), "source")
        self.assertEqual(self.session_count(self.source), 1)

    def test_corrupt_candidate_is_rejected_without_changing_source_or_target(self) -> None:
        self.source.write_bytes(b"not a SQLite database")
        source_before = self.source.read_bytes()
        target_before = self.target.read_bytes()

        with self.assertRaises(CandidateCorruptDatabaseError):
            self.restore()

        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertEqual(self.target.read_bytes(), target_before)

    def test_unsupported_schema_version_is_rejected_without_changing_files(self) -> None:
        connection = sqlite3.connect(self.source)
        try:
            connection.execute("PRAGMA user_version=99")
            connection.commit()
        finally:
            connection.close()
        source_before = self.source.read_bytes()
        target_before = self.target.read_bytes()

        with self.assertRaises(CandidateUnsupportedSchemaVersionError):
            self.restore()

        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertEqual(self.target.read_bytes(), target_before)

    def test_candidate_with_committed_wal_is_rejected_and_never_changes_source(self) -> None:
        connection = sqlite3.connect(self.source)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("UPDATE payload SET value='committed-in-wal'")
            connection.commit()
            self.assertTrue(Path(f"{self.source}-wal").exists())
            source_bytes = self.source.read_bytes()
            target_before = self.target.read_bytes()

            with self.assertRaises(CandidateSidecarError):
                self.restore()

            self.assertEqual(self.source.read_bytes(), source_bytes)
            self.assertEqual(self.value(self.source), "committed-in-wal")
            self.assertEqual(self.target.read_bytes(), target_before)
        finally:
            connection.close()

    def test_each_target_sidecar_aborts_and_is_never_moved_or_deleted(self) -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                sidecar = Path(f"{self.target}{suffix}")
                sidecar.write_bytes(b"operator-owned sidecar")
                target_before = self.target.read_bytes()

                with self.assertRaises(restore.RestoreTargetSidecarError):
                    self.restore()

                self.assertEqual(sidecar.read_bytes(), b"operator-owned sidecar")
                self.assertEqual(self.target.read_bytes(), target_before)
                sidecar.unlink()

    def test_atomic_replacement_failure_preserves_source_and_original_target(self) -> None:
        source_before = self.source.read_bytes()
        target_before = self.target.read_bytes()

        with mock.patch("mipod_core.restore.os.replace", side_effect=OSError("injected")):
            with self.assertRaises(restore.RestoreFilesystemError):
                self.restore()

        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertEqual(self.target.read_bytes(), target_before)
        self.assertEqual(self.value(self.target), "original")
        self.assertEqual(self.session_count(self.target), 2)
        self.assertEqual(list(self.directory.glob(".current.sqlite.restore-*.tmp")), [])

    def test_post_replacement_directory_fsync_failure_is_distinguished(self) -> None:
        with mock.patch(
            "mipod_core.restore._fsync_directory", side_effect=OSError("injected")
        ):
            with self.assertRaises(restore.RestoreDirectorySyncError) as captured:
                self.restore()

        self.assertTrue(captured.exception.replacement_performed)
        self.assertEqual(self.value(self.target), "source")
        self.assertEqual(self.session_count(self.target), 0)

    def test_target_identity_change_during_staging_aborts_before_replace(self) -> None:
        target_before = self.target.read_bytes()
        original_validate = restore.validate_candidate
        calls = 0

        def validate_then_replace_target(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            result = original_validate(*args, **kwargs)
            if calls == 2:
                replacement = self.directory / "replacement.sqlite"
                create_database(replacement, value="external-change", sessions=1)
                os.replace(replacement, self.target)
            return result

        with mock.patch(
            "mipod_core.restore.validate_candidate", side_effect=validate_then_replace_target
        ):
            with self.assertRaises(restore.RestoreTargetChangedError):
                self.restore()

        self.assertNotEqual(self.target.read_bytes(), target_before)
        self.assertEqual(self.value(self.target), "external-change")

    def test_same_file_is_rejected(self) -> None:
        with self.assertRaises(restore.RestorePathError):
            self.restore(self.target)

    def test_operator_preconditions_must_be_explicit(self) -> None:
        with self.assertRaises(restore.RestorePreconditionError):
            restore.restore_database(
                self.source,
                self.target,
                minimum_user_version=SUPPORTED_VERSION,
                maximum_user_version=SUPPORTED_VERSION,
                core_is_stopped=False,
                exclusive_directory_control=True,
            )


if __name__ == "__main__":
    unittest.main()
