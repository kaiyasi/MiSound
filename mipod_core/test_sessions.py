"""Tests for session token persistence, expiry, revocation, and CSRF binding."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unittest

from mipod_core.schema import initialize_schema
from mipod_core.sessions import (
    SESSION_TTL_SECONDS,
    create_csrf_token,
    issue_session,
    revoke_session,
    validate_csrf_token,
    validate_session,
    verify_csrf_token,
)


NOW = 1_800_000_000


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        initialize_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def test_tokens_are_random_and_only_digest_is_persisted(self) -> None:
        token_one, expires_one = issue_session(self.connection, now=NOW)
        token_two, expires_two = issue_session(self.connection, now=NOW)

        self.assertRegex(token_one, re.compile(r"\A[A-Za-z0-9_-]{43}\Z"))
        self.assertEqual(len(token_one), 43)
        self.assertNotEqual(token_one, token_two)
        self.assertEqual(expires_one, NOW + SESSION_TTL_SECONDS)
        self.assertEqual(expires_two, NOW + SESSION_TTL_SECONDS)

        stored_rows = self.connection.execute(
            "SELECT token_hash, expires_at FROM sessions ORDER BY expires_at"
        ).fetchall()
        stored_hashes = {row[0] for row in stored_rows}
        self.assertEqual(
            stored_hashes,
            {
                hashlib.sha256(token_one.encode("ascii")).hexdigest(),
                hashlib.sha256(token_two.encode("ascii")).hexdigest(),
            },
        )
        self.assertNotIn(token_one, repr(stored_rows))
        self.assertNotIn(token_two, repr(stored_rows))

    def test_session_is_valid_until_exact_expiry_boundary(self) -> None:
        token, expires_at = issue_session(self.connection, now=NOW)

        self.assertEqual(validate_session(self.connection, token, now=NOW), expires_at)
        self.assertEqual(
            validate_session(self.connection, token, now=expires_at - 1), expires_at
        )
        self.assertIsNone(validate_session(self.connection, token, now=expires_at))
        self.assertIsNone(validate_session(self.connection, token, now=expires_at + 1))

    def test_revocation_prevents_replay(self) -> None:
        token, _ = issue_session(self.connection, now=NOW)

        self.assertTrue(revoke_session(self.connection, token))
        self.assertFalse(revoke_session(self.connection, token))
        self.assertIsNone(validate_session(self.connection, token, now=NOW))

    def test_csrf_token_is_session_bound_and_malformed_values_fail_closed(self) -> None:
        token_one, _ = issue_session(self.connection, now=NOW)
        token_two, _ = issue_session(self.connection, now=NOW)
        csrf_one = create_csrf_token(token_one)
        csrf_two = create_csrf_token(token_two)

        self.assertIsNotNone(csrf_one)
        self.assertRegex(csrf_one or "", re.compile(r"\A[0-9a-f]{64}\Z"))
        self.assertTrue(verify_csrf_token(token_one, csrf_one))
        self.assertFalse(verify_csrf_token(token_two, csrf_one))
        self.assertFalse(verify_csrf_token(token_one, csrf_two))
        self.assertTrue(validate_csrf_token(self.connection, token_one, csrf_one, now=NOW))
        self.assertFalse(validate_csrf_token(self.connection, token_two, csrf_one, now=NOW))

        for malformed in (None, b"not-a-token", "", "x" * 43, "é" * 43):
            self.assertIsNone(create_csrf_token(malformed))
            self.assertFalse(verify_csrf_token(malformed, csrf_one))
            self.assertFalse(validate_session(self.connection, malformed, now=NOW))
            self.assertFalse(revoke_session(self.connection, malformed))
        self.assertFalse(verify_csrf_token(token_one, None))
        self.assertFalse(verify_csrf_token(token_one, "g" * 64))
        self.assertFalse(verify_csrf_token(token_one, "a" * 63))

    def test_csrf_validation_requires_a_current_session(self) -> None:
        token, expires_at = issue_session(self.connection, now=NOW)
        csrf = create_csrf_token(token)

        self.assertFalse(
            validate_csrf_token(self.connection, token, csrf, now=expires_at)
        )
        self.assertTrue(revoke_session(self.connection, token))
        self.assertFalse(validate_csrf_token(self.connection, token, csrf, now=NOW))

    def test_database_failures_propagate_without_returning_a_token(self) -> None:
        self.connection.execute(
            """
            CREATE TRIGGER reject_session_insert
            BEFORE INSERT ON sessions
            BEGIN
                SELECT RAISE(ABORT, 'injected database failure');
            END
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            issue_session(self.connection, now=NOW)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0
        )

        token, _ = issue_session_without_trigger(self.connection, NOW)
        self.connection.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            validate_session(self.connection, token, now=NOW)
        with self.assertRaises(sqlite3.ProgrammingError):
            revoke_session(self.connection, token)


def issue_session_without_trigger(connection: sqlite3.Connection, now: int) -> tuple[str, int]:
    connection.execute("DROP TRIGGER reject_session_insert")
    return issue_session(connection, now=now)


if __name__ == "__main__":
    unittest.main()
