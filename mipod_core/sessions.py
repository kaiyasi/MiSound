"""Session issuance and session-bound CSRF helpers for MiPod Core.

Only SHA-256 digests of session tokens are persisted. Callers receive the raw
token once and must keep it out of logs. CSRF tokens are deterministic HMACs
bound to a session token; HTTP handlers must also validate that the session is
currently active before authorizing a state-changing request.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Iterator


SESSION_TTL_SECONDS = 12 * 60 * 60
SESSION_TOKEN_BYTES = 32
_SESSION_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_CSRF_TOKEN_RE = re.compile(r"[0-9a-f]{64}\Z")
_CSRF_DOMAIN = b"mipod-core:csrf:v1"
_SAVEPOINT = "mipod_session_operation"
_SQLITE_MAX_INTEGER = (1 << 63) - 1


def _timestamp(now: int | None) -> int:
    if now is None:
        value = int(time.time())
    elif isinstance(now, bool) or not isinstance(now, int):
        raise TypeError("now must be an integer Unix timestamp")
    else:
        value = now

    if value < 0 or value > _SQLITE_MAX_INTEGER - SESSION_TTL_SECONDS:
        raise ValueError("now is outside the supported Unix timestamp range")
    return value


def _connection(connection: sqlite3.Connection) -> None:
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be an open sqlite3.Connection")


def _token_bytes(token: object) -> bytes | None:
    """Return canonical bytes for a token issued by :func:`issue_session`."""

    if not isinstance(token, str) or _SESSION_TOKEN_RE.fullmatch(token) is None:
        return None
    try:
        encoded = token.encode("ascii")
        decoded = base64.urlsafe_b64decode(encoded + b"=")
    except (UnicodeEncodeError, ValueError):
        return None
    if len(decoded) != SESSION_TOKEN_BYTES:
        return None
    canonical = base64.urlsafe_b64encode(decoded).rstrip(b"=")
    if not hmac.compare_digest(canonical, encoded):
        return None
    return encoded


def _token_digest(token: object) -> str | None:
    raw = _token_bytes(token)
    if raw is None:
        return None
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def _atomic_operation(connection: sqlite3.Connection) -> Iterator[None]:
    """Run a write atomically without committing a caller-owned transaction."""

    connection.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        yield
    except BaseException:
        # Preserve the operation's original exception if cleanup also fails.
        try:
            connection.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
        except sqlite3.Error:
            pass
        try:
            connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        except sqlite3.Error:
            pass
        raise
    else:
        connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")


def issue_session(
    connection: sqlite3.Connection, *, now: int | None = None
) -> tuple[str, int]:
    """Create a random session and return ``(raw_token, expires_at)``.

    ``now`` is an integer Unix timestamp intended for deterministic callers
    and tests. Expired rows are removed in the same transaction as issuance.
    Database errors propagate; no raw token is returned if persistence fails.
    """

    _connection(connection)
    issued_at = _timestamp(now)
    expires_at = issued_at + SESSION_TTL_SECONDS
    token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    digest = _token_digest(token)
    # This is generated locally, so a None digest would indicate a broken
    # platform implementation rather than malformed external input.
    if digest is None:  # pragma: no cover - defensive guard
        raise RuntimeError("could not create a valid session token")

    with _atomic_operation(connection):
        connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (issued_at,))
        connection.execute(
            "INSERT INTO sessions (token_hash, expires_at) VALUES (?, ?)",
            (digest, expires_at),
        )
    return token, expires_at


def validate_session(
    connection: sqlite3.Connection,
    token: object,
    *,
    now: int | None = None,
) -> int | None:
    """Return ``expires_at`` for an active token, or ``None`` if invalid.

    A session is expired at its exact expiry second. Malformed tokens fail
    closed without querying the database. Database errors propagate.
    """

    digest = _token_digest(token)
    if digest is None:
        return None
    _connection(connection)
    current_time = _timestamp(now)
    row = connection.execute(
        "SELECT expires_at FROM sessions WHERE token_hash = ?", (digest,)
    ).fetchone()
    if row is None or type(row[0]) is not int:
        return None
    expires_at = row[0]
    if current_time >= expires_at:
        return None
    return expires_at


def revoke_session(connection: sqlite3.Connection, token: object) -> bool:
    """Revoke a token, returning whether an active database row was removed.

    Expired rows may already have been removed during a later issuance, so a
    validly shaped token can return ``False`` when no row remains. Malformed
    tokens fail closed. Database errors propagate.
    """

    digest = _token_digest(token)
    if digest is None:
        return False
    _connection(connection)
    with _atomic_operation(connection):
        cursor = connection.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
        return cursor.rowcount == 1


def create_csrf_token(session_token: object) -> str | None:
    """Create a lowercase-hex HMAC token bound to one session token.

    Returns ``None`` for malformed session tokens. The fixed domain label is
    part of the HMAC message so this MAC cannot be confused with another use
    of the session token.
    """

    raw = _token_bytes(session_token)
    if raw is None:
        return None
    return hmac.new(raw, _CSRF_DOMAIN, hashlib.sha256).hexdigest()


def verify_csrf_token(session_token: object, csrf_token: object) -> bool:
    """Constant-time verify a CSRF token's binding to ``session_token``."""

    expected = create_csrf_token(session_token)
    if expected is None or not isinstance(csrf_token, str):
        return False
    if _CSRF_TOKEN_RE.fullmatch(csrf_token) is None:
        return False
    return hmac.compare_digest(expected, csrf_token)


def validate_csrf_token(
    connection: sqlite3.Connection,
    session_token: object,
    csrf_token: object,
    *,
    now: int | None = None,
) -> bool:
    """Verify CSRF binding only for a currently active persisted session."""

    if validate_session(connection, session_token, now=now) is None:
        return False
    return verify_csrf_token(session_token, csrf_token)


__all__ = [
    "SESSION_TTL_SECONDS",
    "SESSION_TOKEN_BYTES",
    "create_csrf_token",
    "issue_session",
    "revoke_session",
    "validate_csrf_token",
    "validate_session",
    "verify_csrf_token",
]
