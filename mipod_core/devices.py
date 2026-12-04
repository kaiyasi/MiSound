"""SQLite-backed CRUD operations for MiPod Core device records.

The caller owns the connection and must initialize it with
``mipod_core.schema.initialize_schema`` before using this module. Mutating
operations use a SQLite write transaction (or a savepoint inside a caller's
transaction), so version checks and changes are serialized across connections.
"""

from __future__ import annotations

import sqlite3
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Literal, TypeAlias


DeviceType: TypeAlias = Literal["speaker", "light", "other"]
_ALLOWED_DEVICE_TYPES = frozenset({"speaker", "light", "other"})
_FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Cn"})
_UNSET = object()


class DeviceError(Exception):
    """Base class for expected device-operation failures."""


class InvalidDeviceError(DeviceError):
    """A device field, identifier, or expected version is invalid."""


class DeviceNotFoundError(DeviceError):
    """The requested device does not exist."""


class DeviceVersionConflictError(DeviceError):
    """The supplied version is stale."""

    def __init__(self, expected_version: int, current_version: int) -> None:
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"Device version conflict (expected {expected_version}, "
            f"current {current_version})"
        )


class DeviceCapacityError(DeviceError):
    """The database already contains the maximum number of devices."""


@dataclass(frozen=True, slots=True)
class Device:
    """An immutable device record as stored by the shared Core schema."""

    id: str
    name: str
    type: DeviceType
    version: int
    status: Literal["unconfigured"]
    observation_source: None
    observed_at: None

    def as_dict(self) -> dict[str, str | int | None]:
        """Return the record using the field names exposed by the API."""

        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "version": self.version,
            "status": self.status,
            "observation_source": self.observation_source,
            "observed_at": self.observed_at,
        }


@contextmanager
def _write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Serialize an operation, preserving a caller-owned outer transaction."""

    if connection.in_transaction:
        savepoint = f"mipod_device_write_{id(connection):x}"
        connection.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        except BaseException:
            if connection.in_transaction:
                try:
                    connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    connection.execute(f"RELEASE SAVEPOINT {savepoint}")
                except sqlite3.Error:
                    # Keep the original operation error as the useful failure.
                    pass
            raise
        return

    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise


def _check_connection(connection: sqlite3.Connection) -> None:
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be an open sqlite3.Connection")


def _validate_name(name: object) -> str:
    if not isinstance(name, str):
        raise InvalidDeviceError("Device name must be text")

    def reject_forbidden_categories(value: str) -> None:
        if any(unicodedata.category(character) in _FORBIDDEN_NAME_CATEGORIES for character in value):
            raise InvalidDeviceError("Device name contains a forbidden Unicode character")

    reject_forbidden_categories(name)
    try:
        normalized = unicodedata.normalize("NFC", name)
    except (TypeError, ValueError):
        raise InvalidDeviceError("Device name is invalid Unicode text") from None
    reject_forbidden_categories(normalized)

    normalized = unicodedata.normalize("NFC", normalized.strip())
    reject_forbidden_categories(normalized)
    if not 1 <= len(normalized) <= 80:
        raise InvalidDeviceError("Device name must contain 1 to 80 Unicode code points")
    return normalized


def _validate_device_type(device_type: object) -> DeviceType:
    if not isinstance(device_type, str) or device_type not in _ALLOWED_DEVICE_TYPES:
        raise InvalidDeviceError("Device type is invalid")
    return device_type  # type: ignore[return-value]


def _validate_id(device_id: object) -> str:
    if not isinstance(device_id, str):
        raise InvalidDeviceError("Device identifier must be a UUIDv4")
    try:
        parsed = uuid.UUID(device_id)
    except (AttributeError, TypeError, ValueError):
        raise InvalidDeviceError("Device identifier must be a UUIDv4") from None
    if parsed.version != 4:
        raise InvalidDeviceError("Device identifier must be a UUIDv4")
    return str(parsed)


def _validate_version(expected_version: object) -> int:
    if type(expected_version) is not int or expected_version < 1:
        raise InvalidDeviceError("Expected version must be a positive integer")
    return expected_version


def _record(row: tuple[object, ...]) -> Device:
    return Device(
        id=str(row[0]),
        name=str(row[1]),
        type=row[2],  # type: ignore[arg-type]
        version=int(row[3]),
        status=row[4],  # type: ignore[arg-type]
        observation_source=row[5],  # type: ignore[arg-type]
        observed_at=row[6],  # type: ignore[arg-type]
    )


_DEVICE_COLUMNS = (
    "id, name, type, version, status, observation_source, observed_at"
)


def create_device(
    connection: sqlite3.Connection,
    name: str,
    device_type: DeviceType,
) -> Device:
    """Create a device with a server-generated UUIDv4 and version 1.

    Only the name and type are accepted. Status and observation fields are
    supplied by the centralized schema defaults and cannot be set here.
    """

    _check_connection(connection)
    normalized_name = _validate_name(name)
    validated_type = _validate_device_type(device_type)
    device_id = str(uuid.uuid4())

    try:
        with _write_transaction(connection):
            connection.execute(
                "INSERT INTO devices (id, name, type) VALUES (?, ?, ?)",
                (device_id, normalized_name, validated_type),
            )
            row = connection.execute(
                f"SELECT {_DEVICE_COLUMNS} FROM devices WHERE id = ?", (device_id,)
            ).fetchone()
            if row is None:
                raise RuntimeError("Inserted device could not be read back")
            created = _record(row)
    except sqlite3.IntegrityError as error:
        if str(error) == "device_limit":
            raise DeviceCapacityError("Device capacity has been reached") from None
        raise
    return created


def list_devices(connection: sqlite3.Connection) -> list[Device]:
    """Return all device records in deterministic identifier order."""

    _check_connection(connection)
    rows = connection.execute(
        f"SELECT {_DEVICE_COLUMNS} FROM devices ORDER BY id"
    ).fetchall()
    return [_record(row) for row in rows]


def get_device(connection: sqlite3.Connection, device_id: str) -> Device:
    """Return one device or raise :class:`DeviceNotFoundError`."""

    _check_connection(connection)
    validated_id = _validate_id(device_id)
    row = connection.execute(
        f"SELECT {_DEVICE_COLUMNS} FROM devices WHERE id = ?", (validated_id,)
    ).fetchone()
    if row is None:
        raise DeviceNotFoundError("Device not found")
    return _record(row)


def update_device(
    connection: sqlite3.Connection,
    device_id: str,
    expected_version: int,
    *,
    name: str | object = _UNSET,
    device_type: DeviceType | object = _UNSET,
) -> Device:
    """Update the supplied fields and atomically advance the record version.

    At least one of ``name`` or ``device_type`` is required. The expected
    version is checked while holding SQLite's write lock. A version mismatch
    raises :class:`DeviceVersionConflictError` without changing the row.
    """

    _check_connection(connection)
    validated_id = _validate_id(device_id)
    validated_version = _validate_version(expected_version)

    fields: list[str] = []
    values: list[str] = []
    if name is not _UNSET:
        fields.append("name = ?")
        values.append(_validate_name(name))
    if device_type is not _UNSET:
        fields.append("type = ?")
        values.append(_validate_device_type(device_type))
    if not fields:
        raise InvalidDeviceError("At least one device field must be supplied")

    with _write_transaction(connection):
        row = connection.execute(
            "SELECT version FROM devices WHERE id = ?", (validated_id,)
        ).fetchone()
        if row is None:
            raise DeviceNotFoundError("Device not found")
        current_version = int(row[0])
        if current_version != validated_version:
            raise DeviceVersionConflictError(validated_version, current_version)

        assignments = ", ".join(fields)
        values.extend((validated_id, validated_version))
        cursor = connection.execute(
            f"UPDATE devices SET {assignments}, version = version + 1 "
            "WHERE id = ? AND version = ?",
            values,
        )
        if cursor.rowcount != 1:
            # The surrounding write transaction prevents another connection
            # from changing the row between the check and update.
            raise RuntimeError("Device changed during a serialized update")

        updated_row = connection.execute(
            f"SELECT {_DEVICE_COLUMNS} FROM devices WHERE id = ?", (validated_id,)
        ).fetchone()
        if updated_row is None:
            raise RuntimeError("Updated device could not be read back")
        updated = _record(updated_row)
    return updated


def delete_device(
    connection: sqlite3.Connection,
    device_id: str,
    expected_version: int,
) -> None:
    """Delete one device if its current version matches the supplied version."""

    _check_connection(connection)
    validated_id = _validate_id(device_id)
    validated_version = _validate_version(expected_version)

    with _write_transaction(connection):
        row = connection.execute(
            "SELECT version FROM devices WHERE id = ?", (validated_id,)
        ).fetchone()
        if row is None:
            raise DeviceNotFoundError("Device not found")
        current_version = int(row[0])
        if current_version != validated_version:
            raise DeviceVersionConflictError(validated_version, current_version)

        cursor = connection.execute(
            "DELETE FROM devices WHERE id = ? AND version = ?",
            (validated_id, validated_version),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Device changed during a serialized delete")


__all__ = [
    "Device",
    "DeviceCapacityError",
    "DeviceError",
    "DeviceNotFoundError",
    "DeviceType",
    "DeviceVersionConflictError",
    "InvalidDeviceError",
    "create_device",
    "delete_device",
    "get_device",
    "list_devices",
    "update_device",
]
