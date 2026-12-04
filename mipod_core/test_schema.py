from __future__ import annotations

import sqlite3
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from . import schema
from .candidate_validation import validate_candidate
from .restore import restore_database


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path, isolation_level=None)


def _device_values(
    *,
    device_id: str | None = None,
    name: str = "Kitchen speaker",
    device_type: str = "speaker",
    version: int = 1,
    status: str = "unconfigured",
    observation_source: str | None = None,
    observed_at: str | None = None,
) -> tuple[object, ...]:
    return (
        device_id or str(uuid.uuid4()),
        name,
        device_type,
        version,
        status,
        observation_source,
        observed_at,
    )


class SchemaInitializationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary_directory.name)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_fresh_creation_has_required_tables_version_and_wal(self) -> None:
        database = self.directory / "fresh.sqlite3"

        schema.initialize_database(database)

        connection = _connect(database)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )
            }
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            connection.close()

        self.assertEqual(version, schema.SCHEMA_VERSION)
        self.assertTrue({"administrator", "sessions", "devices"} <= tables)
        self.assertEqual(str(journal_mode).lower(), "wal")

    def test_initialization_is_idempotent(self) -> None:
        database = self.directory / "idempotent.sqlite3"
        schema.initialize_database(database)
        connection = _connect(database)
        try:
            before = connection.execute(
                "SELECT type, name, sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
        finally:
            connection.close()

        schema.initialize_database(database)
        connection = _connect(database)
        try:
            after = connection.execute(
                "SELECT type, name, sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
        finally:
            connection.close()

        self.assertEqual(before, after)

    def test_parallel_initializers_serialize_and_succeed(self) -> None:
        database = self.directory / "parallel.sqlite3"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(schema.initialize_database, [database] * 16))

        self.assertEqual(results, [None] * 16)
        connection = _connect(database)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
        self.assertEqual(version, schema.SCHEMA_VERSION)
        self.assertTrue({"administrator", "sessions", "devices"} <= tables)

    def test_newer_schema_is_rejected_without_mutating_database(self) -> None:
        database = self.directory / "newer.sqlite3"
        connection = _connect(database)
        connection.execute(f"PRAGMA user_version = {schema.SCHEMA_VERSION + 1}")
        connection.close()
        before = database.read_bytes()

        with self.assertRaises(schema.NewerSchemaVersionError):
            schema.initialize_database(database)

        self.assertEqual(database.read_bytes(), before)
        self.assertFalse(Path(f"{database}-wal").exists())
        self.assertFalse(Path(f"{database}-journal").exists())

    def test_unrecognized_version_zero_database_is_rejected_unchanged(self) -> None:
        database = self.directory / "unrecognized.sqlite3"
        connection = _connect(database)
        connection.execute("CREATE TABLE legacy_data (value TEXT)")
        connection.close()
        before = database.read_bytes()

        with self.assertRaises(schema.UnrecognizedDatabaseError):
            schema.initialize_database(database)

        self.assertEqual(database.read_bytes(), before)

    def test_current_version_missing_required_trigger_is_rejected(self) -> None:
        database = self.directory / "incomplete.sqlite3"
        schema.initialize_database(database)
        connection = _connect(database)
        try:
            connection.execute("DROP TRIGGER devices_limit_before_insert")
        finally:
            connection.close()

        with self.assertRaises(schema.IncompleteSchemaError):
            schema.initialize_database(database)

    def test_injected_migration_failure_rolls_back_ddl_and_version(self) -> None:
        database = self.directory / "migration-failure.sqlite3"
        create_schema = schema._create_schema

        def fail_after_ddl(connection: sqlite3.Connection) -> None:
            create_schema(connection)
            raise RuntimeError("injected migration failure")

        with patch.object(schema, "_create_schema", side_effect=fail_after_ddl):
            with self.assertRaisesRegex(RuntimeError, "injected migration failure"):
                schema.initialize_database(database)

        connection = _connect(database)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            objects = connection.execute(
                "SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(version, 0)
        self.assertEqual(objects, [])

    def test_table_constraints_and_device_update_contract(self) -> None:
        database = self.directory / "constraints.sqlite3"
        schema.initialize_database(database)
        connection = _connect(database)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO administrator (singleton_id, password_hash) VALUES (2, 'hash')"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO administrator (singleton_id, password_hash) VALUES (1, 'plain-text')"
                )
            connection.execute(
                "INSERT INTO administrator (singleton_id, password_hash) VALUES (1, '$argon2id$encoded')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO administrator (singleton_id, password_hash) VALUES (1, '$argon2id$second')"
                )

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO sessions (token_hash, expires_at) VALUES (?, 100)",
                    ("g" * 64,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO sessions (token_hash, expires_at) VALUES (?, 0)",
                    ("a" * 64,),
                )
            connection.execute(
                "INSERT INTO sessions (token_hash, expires_at) VALUES (?, 100)",
                ("b" * 64,),
            )

            invalid_rows = (
                _device_values(device_type="thermostat"),
                _device_values(version=0),
                _device_values(status="configured"),
                _device_values(observation_source="poller"),
                _device_values(observed_at="2026-10-29T00:00:00Z"),
                _device_values(name=""),
                _device_values(name="x" * 81),
                _device_values(name=" padded "),
                _device_values(device_id="not-a-uuid"),
            )
            for values in invalid_rows:
                with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        "INSERT INTO devices "
                        "(id, name, type, version, status, observation_source, observed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        values,
                    )

            device_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO devices "
                "(id, name, type, version, status, observation_source, observed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                _device_values(device_id=device_id),
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "device_version_must_increment"):
                connection.execute(
                    "UPDATE devices SET name = 'Updated name' WHERE id = ?", (device_id,)
                )
            connection.execute(
                "UPDATE devices SET name = 'Updated name', version = version + 1 WHERE id = ?",
                (device_id,),
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "device_id_immutable"):
                connection.execute(
                    "UPDATE devices SET id = ?, version = version + 1 WHERE id = ?",
                    (str(uuid.uuid4()), device_id),
                )
        finally:
            connection.close()

    def test_device_limit_is_enforced_at_500_rows(self) -> None:
        database = self.directory / "device-limit.sqlite3"
        schema.initialize_database(database)
        connection = _connect(database)
        try:
            rows = [
                (str(uuid.uuid4()), f"Device {index}", "other")
                for index in range(schema.DEVICE_LIMIT)
            ]
            connection.executemany(
                "INSERT INTO devices (id, name, type) VALUES (?, ?, ?)", rows
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0],
                schema.DEVICE_LIMIT,
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "device_limit"):
                connection.execute(
                    "INSERT INTO devices (id, name, type) VALUES (?, ?, ?)",
                    (str(uuid.uuid4()), "Over limit", "other"),
                )
        finally:
            connection.close()

    def test_candidate_validator_and_restore_accept_the_schema(self) -> None:
        source = self.directory / "backup-source.sqlite3"
        target = self.directory / "restore-target.sqlite3"
        schema.initialize_database(source)
        schema.initialize_database(target)

        connection = _connect(source)
        try:
            connection.execute(
                "INSERT INTO sessions (token_hash, expires_at) VALUES (?, ?)",
                ("c" * 64, 4_000_000_000),
            )
        finally:
            connection.close()

        result = validate_candidate(
            source,
            minimum_user_version=schema.SCHEMA_VERSION,
            maximum_user_version=schema.SCHEMA_VERSION,
        )
        self.assertEqual(result.user_version, schema.SCHEMA_VERSION)

        restored = restore_database(
            source,
            target,
            minimum_user_version=schema.SCHEMA_VERSION,
            maximum_user_version=schema.SCHEMA_VERSION,
            core_is_stopped=True,
            exclusive_directory_control=True,
        )
        self.assertTrue(restored.sessions_cleared)
        connection = _connect(target)
        try:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                schema.SCHEMA_VERSION,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0
            )
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
