from __future__ import annotations

import concurrent.futures
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from argon2 import extract_parameters

from mipod_core.login import (
    ARGON2_MEMORY_COST_KIB,
    ARGON2_PARALLELISM,
    ARGON2_TIME_COST,
    AdministratorAlreadyInitializedError,
    AdministratorNotInitializedError,
    PasswordPolicyError,
    _fake_password_hash,
    initialize_administrator,
    login,
    recover_administrator,
    verify_password,
)
from mipod_core.schema import initialize_schema
from mipod_core.sessions import SESSION_TTL_SECONDS, validate_session


class LoginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self._temporary_directory.name) / "login.sqlite3"
        self.connection = self._connect()
        initialize_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self._temporary_directory.cleanup()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(
            self.database_path,
            timeout=30,
            isolation_level=None,
        )

    def _stored_hash(self) -> str:
        row = self.connection.execute(
            "SELECT password_hash FROM administrator WHERE singleton_id = 1"
        ).fetchone()
        self.assertIsNotNone(row)
        return row[0]

    def test_password_policy_and_argon2_parameters(self) -> None:
        with self.assertRaises(PasswordPolicyError):
            initialize_administrator(self.connection, "short")

        password = "initial password 123"
        initialize_administrator(self.connection, password)
        encoded_hash = self._stored_hash()
        parameters = extract_parameters(encoded_hash)

        self.assertEqual(parameters.type.name, "ID")
        self.assertEqual(parameters.memory_cost, ARGON2_MEMORY_COST_KIB)
        self.assertEqual(parameters.time_cost, ARGON2_TIME_COST)
        self.assertEqual(parameters.parallelism, ARGON2_PARALLELISM)
        self.assertNotIn(password, encoded_hash)
        self.assertEqual(verify_password(self.connection, password), True)

    def test_salts_are_random_and_reinitialization_is_rejected(self) -> None:
        initialize_administrator(self.connection, "first password 123")
        first_hash = self._stored_hash()
        with self.assertRaises(AdministratorAlreadyInitializedError):
            initialize_administrator(self.connection, "second password 456")
        recover_administrator(self.connection, "second password 456")
        second_hash = self._stored_hash()

        self.assertNotEqual(first_hash, second_hash)
        self.assertNotEqual(first_hash.split("$")[4], second_hash.split("$")[4])

    def test_concurrent_initialization_has_exactly_one_winner(self) -> None:
        barrier = threading.Barrier(2)

        def initialize(password: str) -> str:
            connection = self._connect()
            try:
                barrier.wait(timeout=10)
                initialize_administrator(connection, password)
                return "initialized"
            except AdministratorAlreadyInitializedError:
                return "already-initialized"
            finally:
                connection.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    initialize,
                    ("concurrent password alpha", "concurrent password bravo"),
                )
            )

        self.assertEqual(results.count("initialized"), 1)
        self.assertEqual(results.count("already-initialized"), 1)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM administrator").fetchone()[0],
            1,
        )

    def test_absent_administrator_uses_argon2_fake_verification(self) -> None:
        fake_parameters = extract_parameters(_fake_password_hash())
        self.assertEqual(fake_parameters.type.name, "ID")
        self.assertEqual(fake_parameters.memory_cost, ARGON2_MEMORY_COST_KIB)
        self.assertEqual(fake_parameters.time_cost, ARGON2_TIME_COST)
        self.assertEqual(fake_parameters.parallelism, ARGON2_PARALLELISM)

        self.assertFalse(verify_password(self.connection, "invalid password"))
        self.assertIsNone(login(self.connection, "invalid password"))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            0,
        )

    def test_invalid_credentials_never_issue_a_session(self) -> None:
        initialize_administrator(self.connection, "correct password 123")

        self.assertFalse(verify_password(self.connection, "incorrect password"))
        self.assertIsNone(login(self.connection, "incorrect password", now=1000))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            0,
        )

    def test_login_issues_a_valid_session_but_persists_only_its_digest(self) -> None:
        password = "valid password 123"
        initialize_administrator(self.connection, password)

        result = login(self.connection, password, now=1000)

        self.assertIsNotNone(result)
        token, expires_at = result
        self.assertEqual(expires_at, 1000 + SESSION_TTL_SECONDS)
        self.assertEqual(validate_session(self.connection, token, now=1000), expires_at)
        token_hash = self.connection.execute(
            "SELECT token_hash FROM sessions"
        ).fetchone()[0]
        self.assertNotEqual(token_hash, token)
        self.assertEqual(len(token_hash), 64)

    def test_recovery_changes_password_and_revokes_all_sessions(self) -> None:
        initialize_administrator(self.connection, "old password 123456")
        first = login(self.connection, "old password 123456", now=1000)
        second = login(self.connection, "old password 123456", now=1001)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)

        recover_administrator(self.connection, "new password 654321")

        self.assertIsNone(validate_session(self.connection, first[0], now=1002))
        self.assertIsNone(validate_session(self.connection, second[0], now=1002))
        self.assertFalse(verify_password(self.connection, "old password 123456"))
        self.assertTrue(verify_password(self.connection, "new password 654321"))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            0,
        )

    def test_recovery_rolls_back_password_change_if_session_revocation_fails(self) -> None:
        old_password = "old password 123456"
        initialize_administrator(self.connection, old_password)
        issued = login(self.connection, old_password, now=1000)
        self.assertIsNotNone(issued)
        old_hash = self._stored_hash()
        self.connection.execute(
            "CREATE TRIGGER prevent_session_revoke BEFORE DELETE ON sessions "
            "BEGIN SELECT RAISE(ABORT, 'forced revocation failure'); END"
        )

        with self.assertRaises(sqlite3.IntegrityError):
            recover_administrator(self.connection, "new password 654321")

        self.assertEqual(self._stored_hash(), old_hash)
        self.assertTrue(verify_password(self.connection, old_password))
        self.assertIsNotNone(validate_session(self.connection, issued[0], now=1001))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            1,
        )

    def test_recovery_requires_an_existing_administrator(self) -> None:
        with self.assertRaises(AdministratorNotInitializedError):
            recover_administrator(self.connection, "valid recovery password")


if __name__ == "__main__":
    unittest.main()
