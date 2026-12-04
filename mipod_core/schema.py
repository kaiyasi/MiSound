"""Central SQLite schema initialization for MiPod Core.

Schema contract, version 1:

* ``PRAGMA user_version`` is the sole schema-version source and is updated in
  the same transaction as schema creation.
* ``administrator`` is a singleton slot (key 1) for the encoded Argon2id
  password verifier. Authentication and password creation are outside this
  module.
* ``sessions`` stores only a lowercase SHA-256 token digest and its absolute
  Unix expiry time. Session issuance, validation, and revocation are outside
  this module.
* ``devices`` stores UUIDv4 identifiers, normalized display names, a constrained
  device type, a positive optimistic-concurrency version, and the fixed
  ``unconfigured`` state with null observations. The database checks basic
  name length and trimming; the API must additionally NFC-normalize names and
  reject Unicode Cc, Cf, Cs, and unassigned code points.
* Device rows are limited to 500. Updates must advance the version by exactly
  one and cannot change the identifier. Application code remains responsible
  for generating identifiers and incrementing versions correctly.
* File-backed databases use SQLite WAL mode. SQLite places the WAL and other
  journal files alongside the database file.

Initialization is serialized with ``BEGIN IMMEDIATE``. Unknown nonempty
version-zero databases and databases from newer schema versions are rejected
before any schema changes are made. A failed migration rolls back all DDL and
the ``user_version`` update.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import TypeAlias


SCHEMA_VERSION = 1
DEVICE_LIMIT = 500
BUSY_TIMEOUT_MS = 30_000

DatabasePath: TypeAlias = str | os.PathLike[str]


class SchemaInitializationError(RuntimeError):
    """Base class for an incompatible or incomplete database schema."""


class NewerSchemaVersionError(SchemaInitializationError):
    """The database was created by a newer MiPod Core schema."""

    def __init__(self, found_version: int, supported_version: int) -> None:
        self.found_version = found_version
        self.supported_version = supported_version
        super().__init__(
            f"Database schema version {found_version} is newer than supported "
            f"version {supported_version}"
        )


class UnsupportedSchemaVersionError(SchemaInitializationError):
    """The database version is not a version this module can migrate."""

    def __init__(self, found_version: int, supported_version: int) -> None:
        self.found_version = found_version
        self.supported_version = supported_version
        super().__init__(
            f"Database schema version {found_version} cannot be migrated to "
            f"version {supported_version}"
        )


class UnrecognizedDatabaseError(SchemaInitializationError):
    """A version-zero database already contains application schema objects."""


class IncompleteSchemaError(SchemaInitializationError):
    """A database claims the current version but is missing required tables."""


class JournalModeError(SchemaInitializationError):
    """A file-backed database could not be placed in WAL mode."""


_REQUIRED_SCHEMA_OBJECTS = frozenset(
    {
        ("table", "administrator"),
        ("table", "sessions"),
        ("table", "devices"),
        ("index", "sessions_expiry_idx"),
        ("trigger", "devices_limit_before_insert"),
        ("trigger", "devices_id_immutable"),
        ("trigger", "devices_version_increment"),
    }
)


def _application_schema_objects(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = connection.execute(
        "SELECT type, name FROM sqlite_schema "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE administrator (
            singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
            password_hash TEXT NOT NULL
                CHECK (
                    typeof(password_hash) = 'text'
                    AND length(password_hash) > 10
                    AND substr(password_hash, 1, 10) = '$argon2id$'
                )
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE sessions (
            token_hash TEXT PRIMARY KEY
                CHECK (
                    typeof(token_hash) = 'text'
                    AND length(token_hash) = 64
                    AND token_hash NOT GLOB '*[^0-9a-f]*'
                ),
            expires_at INTEGER NOT NULL
                CHECK (typeof(expires_at) = 'integer' AND expires_at > 0)
        )
        """
    )
    connection.execute("CREATE INDEX sessions_expiry_idx ON sessions (expires_at)")
    connection.execute(
        """
        CREATE TABLE devices (
            id TEXT PRIMARY KEY
                CHECK (
                    typeof(id) = 'text'
                    AND length(id) = 36
                    AND substr(id, 9, 1) = '-'
                    AND substr(id, 14, 1) = '-'
                    AND substr(id, 19, 1) = '-'
                    AND substr(id, 24, 1) = '-'
                    AND substr(id, 15, 1) = '4'
                    AND substr(id, 20, 1) IN ('8', '9', 'a', 'b')
                    AND length(replace(id, '-', '')) = 32
                    AND replace(id, '-', '') NOT GLOB '*[^0-9a-f]*'
                ),
            name TEXT NOT NULL
                CHECK (
                    typeof(name) = 'text'
                    AND length(name) BETWEEN 1 AND 80
                    AND name = trim(name)
                ),
            type TEXT NOT NULL
                CHECK (type IN ('speaker', 'light', 'other')),
            version INTEGER NOT NULL DEFAULT 1
                CHECK (typeof(version) = 'integer' AND version >= 1),
            status TEXT NOT NULL DEFAULT 'unconfigured'
                CHECK (status = 'unconfigured'),
            observation_source TEXT DEFAULT NULL
                CHECK (observation_source IS NULL),
            observed_at TEXT DEFAULT NULL
                CHECK (observed_at IS NULL)
        )
        """
    )
    connection.execute(
        f"""
        CREATE TRIGGER devices_limit_before_insert
        BEFORE INSERT ON devices
        WHEN (SELECT COUNT(*) FROM devices) >= {DEVICE_LIMIT}
        BEGIN
            SELECT RAISE(ABORT, 'device_limit');
        END
        """
    )
    connection.execute(
        """
        CREATE TRIGGER devices_id_immutable
        BEFORE UPDATE OF id ON devices
        WHEN NEW.id IS NOT OLD.id
        BEGIN
            SELECT RAISE(ABORT, 'device_id_immutable');
        END
        """
    )
    connection.execute(
        """
        CREATE TRIGGER devices_version_increment
        BEFORE UPDATE ON devices
        WHEN NEW.version != OLD.version + 1
        BEGIN
            SELECT RAISE(ABORT, 'device_version_must_increment');
        END
        """
    )


def _enable_wal(connection: sqlite3.Connection) -> None:
    row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
    mode = "" if row is None else str(row[0]).lower()
    if mode == "wal":
        return

    database_rows = connection.execute("PRAGMA database_list").fetchall()
    main_database = next((row for row in database_rows if row[1] == "main"), None)
    filename = "" if main_database is None else str(main_database[2])
    if filename:
        raise JournalModeError("File-backed database could not enter WAL mode")


def initialize_schema(connection: sqlite3.Connection) -> None:
    """Initialize a caller-owned SQLite connection to the current schema.

    The connection must be open, writable, and outside an existing transaction.
    It remains open when this function returns. Callers may use a separate
    connection per worker; SQLite serializes concurrent initializers.
    """

    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be an open sqlite3.Connection")
    if connection.in_transaction:
        raise SchemaInitializationError(
            "Schema initialization cannot run inside a caller-owned transaction"
        )

    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    connection.execute("PRAGMA foreign_keys = ON")

    try:
        connection.execute("BEGIN IMMEDIATE")
        version_row = connection.execute("PRAGMA user_version").fetchone()
        if version_row is None:
            raise SchemaInitializationError("SQLite did not return user_version")
        version = int(version_row[0])

        if version > SCHEMA_VERSION:
            raise NewerSchemaVersionError(version, SCHEMA_VERSION)
        if version < 0:
            raise UnsupportedSchemaVersionError(version, SCHEMA_VERSION)

        schema_objects = _application_schema_objects(connection)
        if version == 0:
            if schema_objects:
                raise UnrecognizedDatabaseError(
                    "Version-zero database contains unrecognized schema objects"
                )
            _create_schema(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version == SCHEMA_VERSION:
            missing = sorted(_REQUIRED_SCHEMA_OBJECTS - set(schema_objects))
            if missing:
                raise IncompleteSchemaError(
                    "Current schema is missing required objects: "
                    + ", ".join(f"{object_type} {name}" for object_type, name in missing)
                )
        else:
            raise UnsupportedSchemaVersionError(version, SCHEMA_VERSION)

        connection.commit()
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise

    _enable_wal(connection)


def initialize_database(database: DatabasePath) -> None:
    """Open ``database``, initialize it, and close the connection.

    This convenience entry point is intended for persistent database paths.
    Use :func:`initialize_schema` when the caller needs to retain an existing
    connection, including for an in-memory database.
    """

    try:
        raw_path = os.fspath(database)
    except (TypeError, ValueError) as error:
        raise TypeError("database must be a filesystem path") from error
    if not isinstance(raw_path, str):
        raise TypeError("database path must be text")

    connection = sqlite3.connect(
        Path(raw_path),
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    try:
        initialize_schema(connection)
    finally:
        connection.close()


__all__ = [
    "DEVICE_LIMIT",
    "SCHEMA_VERSION",
    "IncompleteSchemaError",
    "JournalModeError",
    "NewerSchemaVersionError",
    "SchemaInitializationError",
    "UnrecognizedDatabaseError",
    "UnsupportedSchemaVersionError",
    "initialize_database",
    "initialize_schema",
]
