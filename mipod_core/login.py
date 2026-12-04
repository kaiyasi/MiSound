"""Administrator initialization, authentication, and local recovery.

This module exposes Python APIs only. Callers are responsible for collecting
passwords without placing them in command-line arguments, environment
variables, or logs.
"""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from .sessions import issue_session


PASSWORD_MIN_LENGTH = 12
ARGON2_MEMORY_COST_KIB = 64 * 1024
ARGON2_TIME_COST = 3
ARGON2_PARALLELISM = 1
ARGON2_HASH_LENGTH = 32
ARGON2_SALT_LENGTH = 16
_BUSY_TIMEOUT_MS = 30_000

_PASSWORD_HASHER = PasswordHasher(
    time_cost=ARGON2_TIME_COST,
    memory_cost=ARGON2_MEMORY_COST_KIB,
    parallelism=ARGON2_PARALLELISM,
    hash_len=ARGON2_HASH_LENGTH,
    salt_len=ARGON2_SALT_LENGTH,
)
_FAKE_PASSWORD_HASH = _PASSWORD_HASHER.hash(secrets.token_urlsafe(48))


class AdministratorError(RuntimeError):
    """Base class for administrator lifecycle errors."""


class AdministratorAlreadyInitializedError(AdministratorError):
    """An administrator already occupies the singleton database slot."""


class AdministratorNotInitializedError(AdministratorError):
    """An operation requiring an administrator found none."""


class PasswordPolicyError(ValueError):
    """A new administrator password does not meet the minimum policy."""


class TransactionOwnershipError(AdministratorError):
    """An operation was called inside a transaction owned by its caller."""


def _connection(connection: sqlite3.Connection) -> None:
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be an open sqlite3.Connection")


def _new_password(password: object) -> str:
    if not isinstance(password, str):
        raise PasswordPolicyError("password must be text")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise PasswordPolicyError(
            f"password must contain at least {PASSWORD_MIN_LENGTH} characters"
        )
    try:
        password.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PasswordPolicyError("password must be valid Unicode text") from error
    return password


def _verification_password(password: object) -> str:
    """Convert malformed login input to a value that still gets verified."""

    if isinstance(password, str):
        try:
            password.encode("utf-8")
        except UnicodeEncodeError:
            return ""
        return password
    if isinstance(password, bytes):
        try:
            return password.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    return ""


@contextmanager
def _immediate_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """Serialize an authentication mutation and roll it back on any failure."""

    _connection(connection)
    if connection.in_transaction:
        raise TransactionOwnershipError(
            "administrator operations require a connection outside a transaction"
        )
    connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise


def _fake_password_hash() -> str:
    """Return one process-local Argon2id verifier for absent-admin checks."""

    return _FAKE_PASSWORD_HASH


def _verify_hash(encoded_hash: str, password: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(encoded_hash, password)
    except VerificationError:
        return False


def _verify_password_locked(
    connection: sqlite3.Connection, password: object
) -> bool:
    row = connection.execute(
        "SELECT password_hash FROM administrator WHERE singleton_id = 1"
    ).fetchone()
    supplied = _verification_password(password)
    if row is None:
        _verify_hash(_fake_password_hash(), supplied)
        return False

    encoded_hash = row[0]
    if not isinstance(encoded_hash, str):
        _verify_hash(_fake_password_hash(), supplied)
        return False
    return _verify_hash(encoded_hash, supplied)


def initialize_administrator(
    connection: sqlite3.Connection, password: str
) -> None:
    """Create the single administrator, failing if another initializer won.

    The Argon2id work is done before taking the database write lock. The
    singleton primary key and immediate transaction ensure concurrent calls
    can produce at most one successful initialization.
    """

    _connection(connection)
    valid_password = _new_password(password)
    encoded_hash = _PASSWORD_HASHER.hash(valid_password)

    with _immediate_transaction(connection):
        row = connection.execute(
            "SELECT 1 FROM administrator WHERE singleton_id = 1"
        ).fetchone()
        if row is not None:
            raise AdministratorAlreadyInitializedError(
                "administrator is already initialized"
            )
        connection.execute(
            "INSERT INTO administrator (singleton_id, password_hash) "
            "VALUES (1, ?)",
            (encoded_hash,),
        )


def verify_password(connection: sqlite3.Connection, password: object) -> bool:
    """Verify a password, using a fake Argon2id verifier when no admin exists."""

    _connection(connection)
    return _verify_password_locked(connection, password)


def login(
    connection: sqlite3.Connection,
    password: object,
    *,
    now: int | None = None,
) -> tuple[str, int] | None:
    """Verify credentials and issue ``(session_token, expires_at)`` on success.

    Verification and session insertion share one immediate transaction with
    password recovery, so an old password cannot issue a session after a
    completed recovery has revoked all prior sessions.
    """

    _connection(connection)
    with _immediate_transaction(connection):
        if not _verify_password_locked(connection, password):
            return None
        return issue_session(connection, now=now)


def recover_administrator(
    connection: sqlite3.Connection, new_password: str
) -> None:
    """Replace the administrator password and revoke every session atomically."""

    _connection(connection)
    valid_password = _new_password(new_password)
    encoded_hash = _PASSWORD_HASHER.hash(valid_password)

    with _immediate_transaction(connection):
        cursor = connection.execute(
            "UPDATE administrator SET password_hash = ? WHERE singleton_id = 1",
            (encoded_hash,),
        )
        if cursor.rowcount != 1:
            raise AdministratorNotInitializedError(
                "administrator is not initialized"
            )
        connection.execute("DELETE FROM sessions")


__all__ = [
    "ARGON2_HASH_LENGTH",
    "ARGON2_MEMORY_COST_KIB",
    "ARGON2_PARALLELISM",
    "ARGON2_SALT_LENGTH",
    "ARGON2_TIME_COST",
    "PASSWORD_MIN_LENGTH",
    "AdministratorAlreadyInitializedError",
    "AdministratorError",
    "AdministratorNotInitializedError",
    "PasswordPolicyError",
    "TransactionOwnershipError",
    "initialize_administrator",
    "login",
    "recover_administrator",
    "verify_password",
]
