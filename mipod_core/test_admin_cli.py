"""Acceptance tests for the local-only administration CLI."""

from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from .admin_cli import main
from .login import initialize_administrator, login, verify_password
from .schema import initialize_database


class AdminCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary_directory.name)
        self.database = self.root / "core.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def invoke(self, argv: list[str], stdin_text: str = "") -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        status = main(
            argv,
            stdin=io.StringIO(stdin_text),
            stdout=stdout,
            stderr=stderr,
        )
        return status, stdout.getvalue(), stderr.getvalue()

    def _create_initialized_database(self, password: str) -> None:
        initialize_database(self.database)
        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            initialize_administrator(connection, password)
        finally:
            connection.close()

    def test_init_duplicate_and_recovery_keep_password_out_of_output(self) -> None:
        old_password = "init-secret-sentinel-9462"
        new_password = "recovery-secret-sentinel-3107"
        args = ["init-admin", "--database", str(self.database)]

        status, output, error = self.invoke(args, old_password + "\n")
        self.assertEqual(status, 0)
        self.assertIn("initialized", output)
        self.assertNotIn(old_password, output + error)
        self.assertNotIn(old_password, args)

        status, output, error = self.invoke(args, old_password + "\n")
        self.assertEqual(status, 1)
        self.assertIn("already initialized", error)
        self.assertNotIn(old_password, output + error)

        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            session = login(connection, old_password)
            self.assertIsNotNone(session)
        finally:
            connection.close()

        recovery_args = ["recover-admin", "--database", str(self.database)]
        status, output, error = self.invoke(recovery_args, new_password + "\n")
        self.assertEqual(status, 0)
        self.assertIn("sessions were revoked", output)
        self.assertNotIn(new_password, output + error)
        self.assertNotIn(new_password, recovery_args)

        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0
            )
            self.assertFalse(verify_password(connection, old_password))
            self.assertTrue(verify_password(connection, new_password))
        finally:
            connection.close()

    def test_backup_restore_clears_sessions_and_never_overwrites_backup(self) -> None:
        password = "backup-test-secret-6382"
        self._create_initialized_database(password)
        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            self.assertIsNotNone(login(connection, password))
        finally:
            connection.close()

        backup_directory = self.root / "backups"
        backup_directory.mkdir()
        backup = backup_directory / "core-backup.sqlite3"
        backup_args = [
            "backup",
            "--database",
            str(self.database),
            "--destination",
            str(backup),
        ]
        status, output, error = self.invoke(backup_args)
        self.assertEqual(status, 0, error)
        self.assertTrue(backup.is_file())
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)

        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1
            )
            connection.execute(
                "INSERT INTO devices (id, name, type) VALUES (?, ?, ?)",
                (str(uuid.uuid4()), "After backup", "other"),
            )
        finally:
            connection.close()

        original_backup = backup.read_bytes()
        status, output, error = self.invoke(backup_args)
        self.assertEqual(status, 1)
        self.assertIn("never overwritten", error)
        self.assertEqual(backup.read_bytes(), original_backup)

        restore_args = [
            "restore",
            "--database",
            str(self.database),
            "--source",
            str(backup),
            "--core-stopped",
            "--exclusive-directory-control",
        ]
        status, output, error = self.invoke(restore_args)
        self.assertEqual(status, 0, error)
        self.assertTrue(backup.is_file())

        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0
            )
        finally:
            connection.close()

    def test_invalid_restore_preserves_target_and_requires_confirmations(self) -> None:
        initialize_database(self.database)
        invalid_backup = self.root / "invalid.sqlite3"
        invalid_backup.write_bytes(b"not a sqlite backup")
        target_before = self.database.read_bytes()

        missing_confirmation_args = [
            "restore",
            "--database",
            str(self.database),
            "--source",
            str(invalid_backup),
        ]
        status, output, error = self.invoke(missing_confirmation_args)
        self.assertEqual(status, 2)
        self.assertIn("explicit confirmation", error)
        self.assertEqual(self.database.read_bytes(), target_before)

        invalid_restore_args = [
            *missing_confirmation_args,
            "--core-stopped",
            "--exclusive-directory-control",
        ]
        status, output, error = self.invoke(invalid_restore_args)
        self.assertEqual(status, 1)
        self.assertIn("target database was preserved", error)
        self.assertEqual(self.database.read_bytes(), target_before)

    def test_help_and_invalid_password_option_do_not_reflect_argument_text(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        self.assertEqual(main(["--help"], stdout=stdout, stderr=stderr), 0)
        self.assertIn("restore", stdout.getvalue())
        self.assertNotIn("--password", stdout.getvalue())

        secret = "argv-secret-sentinel-8123"
        status, output, error = self.invoke(
            ["init-admin", "--database", str(self.database), "--password", secret]
        )
        self.assertEqual(status, 2)
        self.assertNotIn(secret, output + error)
        self.assertFalse(self.database.exists())

    def test_short_password_does_not_create_database(self) -> None:
        status, output, error = self.invoke(
            ["init-admin", "--database", str(self.database)], "short\n"
        )
        self.assertEqual(status, 1)
        self.assertIn("minimum password policy", error)
        self.assertFalse(self.database.exists())

    def test_tty_password_uses_hidden_prompt_and_confirmation(self) -> None:
        class TerminalInput(io.StringIO):
            def isatty(self) -> bool:
                return True

        password = "tty-secret-sentinel-5718"
        stdout = io.StringIO()
        stderr = io.StringIO()
        terminal = TerminalInput()
        with (
            patch("sys.stdin", terminal),
            patch(
                "mipod_core.admin_cli.getpass.getpass",
                side_effect=[password, password],
            ) as password_prompt,
        ):
            status = main(
                ["init-admin", "--database", str(self.database)],
                stdout=stdout,
                stderr=stderr,
            )

        self.assertEqual(status, 0)
        self.assertEqual(password_prompt.call_count, 2)
        self.assertTrue(
            all(call.kwargs["stream"] is stderr for call in password_prompt.call_args_list)
        )
        self.assertNotIn(password, stdout.getvalue() + stderr.getvalue())


if __name__ == "__main__":  # pragma: no cover - module entrypoint
    unittest.main()
