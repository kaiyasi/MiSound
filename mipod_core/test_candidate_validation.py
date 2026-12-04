"""Tests for independent, read-only SQLite backup candidate validation."""

import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mipod_core.candidate_validation import (
    CandidateCorruptDatabaseError,
    CandidateMissingSessionsTableError,
    CandidateSidecarError,
    CandidateUnsupportedSchemaVersionError,
    CandidateValidationResult,
    validate_candidate,
)


SUPPORTED_MINIMUM = 1
SUPPORTED_MAXIMUM = 1


def create_database(path, *, user_version=1, with_sessions=True):
    connection = sqlite3.connect(path)
    try:
        if with_sessions:
            connection.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        connection.execute(f"PRAGMA user_version = {int(user_version)}")
        connection.commit()
    finally:
        connection.close()


def candidate_snapshot(path):
    """Capture bytes and permissions for a candidate and all possible sidecars."""

    captured = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        member = Path(f"{path}{suffix}")
        if not os.path.lexists(member):
            continue
        metadata = os.lstat(member)
        if member.is_symlink():
            content = ("symlink", os.readlink(member))
        elif member.is_file():
            content = ("file", member.read_bytes())
        else:
            content = ("other", metadata.st_mode, metadata.st_size)
        captured[suffix] = (metadata.st_mode, content)
    return captured


class CandidateValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary_directory.name)
        self.candidate = self.directory / "backup.sqlite3"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def validate(self, candidate=None):
        return validate_candidate(
            self.candidate if candidate is None else candidate,
            minimum_user_version=SUPPORTED_MINIMUM,
            maximum_user_version=SUPPORTED_MAXIMUM,
        )

    def assert_unchanged(self, before):
        self.assertEqual(candidate_snapshot(self.candidate), before)

    def test_valid_standalone_backup_passes_without_changes(self):
        create_database(self.candidate)
        before = candidate_snapshot(self.candidate)

        result = self.validate()

        self.assertIsInstance(result, CandidateValidationResult)
        self.assertEqual(result.path, self.candidate)
        self.assertEqual(result.user_version, 1)
        self.assertEqual(result.integrity_check, "ok")
        self.assert_unchanged(before)

    def test_corrupted_database_is_rejected_and_preserved(self):
        create_database(self.candidate)
        contents = bytearray(self.candidate.read_bytes())
        contents[100] = 0
        self.candidate.write_bytes(contents)
        before = candidate_snapshot(self.candidate)

        with self.assertRaises(CandidateCorruptDatabaseError):
            self.validate()

        self.assert_unchanged(before)

    def test_too_new_schema_version_is_rejected_and_preserved(self):
        create_database(self.candidate, user_version=2)
        before = candidate_snapshot(self.candidate)

        with self.assertRaises(CandidateUnsupportedSchemaVersionError) as raised:
            self.validate()

        self.assertEqual(raised.exception.user_version, 2)
        self.assert_unchanged(before)

    def test_missing_sessions_table_is_rejected_and_preserved(self):
        create_database(self.candidate, with_sessions=False)
        before = candidate_snapshot(self.candidate)

        with self.assertRaises(CandidateMissingSessionsTableError):
            self.validate()

        self.assert_unchanged(before)

    def test_each_empty_candidate_sidecar_is_rejected_and_preserved(self):
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(sidecar=suffix):
                if self.candidate.exists():
                    self.candidate.unlink()
                for existing_suffix in ("-wal", "-shm", "-journal"):
                    Path(f"{self.candidate}{existing_suffix}").unlink(missing_ok=True)
                create_database(self.candidate)
                sidecar = Path(f"{self.candidate}{suffix}")
                sidecar.write_bytes(b"")
                before = candidate_snapshot(self.candidate)

                with self.assertRaises(CandidateSidecarError) as raised:
                    self.validate()

                self.assertEqual(raised.exception.sidecars, (suffix,))
                self.assert_unchanged(before)

    def test_committed_wal_update_is_rejected_and_avoids_stale_main_file_read(self):
        create_database(self.candidate)
        connection = sqlite3.connect(self.candidate, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            stale_main_copy = self.directory / "stale-main-only.sqlite3"
            shutil.copyfile(self.candidate, stale_main_copy)

            connection.execute("INSERT INTO sessions (id) VALUES ('committed-in-wal')")
            wal_path = Path(f"{self.candidate}-wal")
            self.assertTrue(wal_path.exists())
            self.assertGreater(wal_path.stat().st_size, 0)

            wal_visible_count = connection.execute(
                "SELECT COUNT(*) FROM sessions"
            ).fetchone()[0]
            stale_connection = sqlite3.connect(stale_main_copy)
            try:
                stale_main_count = stale_connection.execute(
                    "SELECT COUNT(*) FROM sessions"
                ).fetchone()[0]
            finally:
                stale_connection.close()

            self.assertEqual(wal_visible_count, 1)
            self.assertEqual(stale_main_count, 0)
            before = candidate_snapshot(self.candidate)

            with self.assertRaises(CandidateSidecarError) as raised:
                self.validate()

            self.assertIn("-wal", raised.exception.sidecars)
            self.assert_unchanged(before)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
