"""Local-only command line tools for MiPod Core administration.

Passwords are read from a terminal without echo, or from one line on stdin.
There are deliberately no password command-line options or environment
variable inputs. Restore is an offline operation: the operator must confirm
that Core is stopped and that both containing directories remain under their
exclusive control for the full operation. The CLI cannot enforce those
operational conditions.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import sqlite3
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from .login import (
    AdministratorAlreadyInitializedError,
    AdministratorNotInitializedError,
    PASSWORD_MIN_LENGTH,
    PasswordPolicyError,
    initialize_administrator,
    recover_administrator,
)
from .candidate_validation import CandidateValidationError
from .online_backup import (
    BackupDestinationExistsError,
    BackupDirectorySyncError,
    OnlineBackupError,
    create_online_backup,
)
from .restore import RestoreDirectorySyncError, RestoreError, restore_database
from .schema import SCHEMA_VERSION, initialize_database, initialize_schema


class _UsageError(Exception):
    """A sanitized command-line usage error."""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse includes unrecognized arguments in ``message``. Avoid
        # reflecting arbitrary command-line text back to the terminal.
        raise _UsageError("Invalid command line. Use --help for usage.")


class _InputError(Exception):
    """Password input could not be read safely."""


def _parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="mipod-core-admin",
        description="Local-only administrator, backup, and restore commands.",
        epilog=(
            "For non-interactive administrator commands, provide the password as "
            "one stdin line. No password is accepted as an argument or environment variable."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    init_parser = commands.add_parser(
        "init-admin",
        help="initialize the single administrator",
        description="Create the single administrator using a password from TTY or stdin.",
    )
    init_parser.add_argument("--database", required=True, help="SQLite database path")

    recovery_parser = commands.add_parser(
        "recover-admin",
        help="replace the administrator password and revoke all sessions",
        description="Replace the administrator password using a password from TTY or stdin.",
    )
    recovery_parser.add_argument("--database", required=True, help="SQLite database path")

    backup_parser = commands.add_parser(
        "backup",
        help="create a new session-free online backup",
        description=(
            "Create a consistent SQLite online backup at a new destination. "
            "Choose a protected destination outside the live data volume."
        ),
    )
    backup_parser.add_argument("--database", required=True, help="SQLite database path")
    backup_parser.add_argument(
        "--destination", required=True, help="new backup file path; existing files are never replaced"
    )

    restore_parser = commands.add_parser(
        "restore",
        help="restore a backup while Core is stopped",
        description=(
            "Restore an offline backup. You must stop Core and retain exclusive "
            "control of the source and destination directories throughout the operation. "
            "These conditions are operator-confirmed and cannot be enforced by this CLI."
        ),
    )
    restore_parser.add_argument("--database", required=True, help="existing target database path")
    restore_parser.add_argument("--source", required=True, help="closed, standalone backup file")
    restore_parser.add_argument(
        "--core-stopped",
        action="store_true",
        help="confirm Core has been stopped and will remain stopped",
    )
    restore_parser.add_argument(
        "--exclusive-directory-control",
        action="store_true",
        help="confirm exclusive control of both containing directories",
    )
    return parser


def _read_password(
    stdin: TextIO,
    stderr: TextIO,
    *,
    confirm: bool,
) -> str:
    """Read one password from TTY or stdin without adding it to argv/env."""

    try:
        is_terminal = bool(stdin.isatty())
    except (AttributeError, OSError):
        is_terminal = False

    if is_terminal and stdin is sys.stdin:
        password = getpass.getpass("Password: ", stream=stderr)
        if confirm:
            repeated = getpass.getpass("Confirm password: ", stream=stderr)
            if password != repeated:
                raise _InputError("Passwords did not match.")
        return password

    line = stdin.readline()
    if line == "":
        raise _InputError("Password input is required on stdin.")
    password = line.removesuffix("\n").removesuffix("\r")
    return password


def _existing_database(path_text: str) -> Path:
    """Require an existing regular database for non-initializing operations."""

    path = Path(path_text)
    try:
        metadata = path.lstat()
    except OSError as error:
        raise OSError("database is unavailable") from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise OSError("database is unavailable")
    return path


def _validate_password_input(password: str) -> None:
    # Reject an invalid value before schema initialization can create or alter
    # the database. The login module applies the same policy at the boundary.
    if len(password) < PASSWORD_MIN_LENGTH:
        raise PasswordPolicyError("password is too short")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError as error:
        raise PasswordPolicyError("password is not valid Unicode text") from error


def _open_existing_database(path_text: str) -> sqlite3.Connection:
    path = _existing_database(path_text)
    return sqlite3.connect(path, timeout=30, isolation_level=None)


def _run_init(database: str, stdin: TextIO, stderr: TextIO) -> str:
    password = _read_password(stdin, stderr, confirm=True)
    _validate_password_input(password)
    initialize_database(database)
    connection = sqlite3.connect(database, timeout=30, isolation_level=None)
    try:
        initialize_administrator(connection, password)
    finally:
        connection.close()
    return "Administrator initialized."


def _run_recovery(database: str, stdin: TextIO, stderr: TextIO) -> str:
    password = _read_password(stdin, stderr, confirm=True)
    _validate_password_input(password)
    connection = _open_existing_database(database)
    try:
        initialize_schema(connection)
        recover_administrator(connection, password)
    finally:
        connection.close()
    return "Administrator password recovered; all sessions were revoked."


def _run_backup(database: str, destination: str) -> str:
    connection = _open_existing_database(database)
    try:
        initialize_schema(connection)
        result = create_online_backup(connection, destination)
    finally:
        connection.close()
    return f"Backup created (schema version {result.user_version}; sessions cleared)."


def _run_restore(
    database: str,
    source: str,
    *,
    core_is_stopped: bool,
    exclusive_directory_control: bool,
) -> str:
    target = _existing_database(database)
    result = restore_database(
        source,
        target,
        minimum_user_version=SCHEMA_VERSION,
        maximum_user_version=SCHEMA_VERSION,
        core_is_stopped=core_is_stopped,
        exclusive_directory_control=exclusive_directory_control,
    )
    return f"Restore completed (schema version {result.user_version}; sessions cleared)."


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the local administrative CLI and return a process exit status."""

    input_stream = sys.stdin if stdin is None else stdin
    output_stream = sys.stdout if stdout is None else stdout
    error_stream = sys.stderr if stderr is None else stderr
    parser = _parser()

    try:
        with contextlib.redirect_stdout(output_stream), contextlib.redirect_stderr(error_stream):
            try:
                args = parser.parse_args(argv)
            except SystemExit as error:
                return int(error.code or 0)

        if args.command == "init-admin":
            message = _run_init(args.database, input_stream, error_stream)
        elif args.command == "recover-admin":
            message = _run_recovery(args.database, input_stream, error_stream)
        elif args.command == "backup":
            message = _run_backup(args.database, args.destination)
        elif args.command == "restore":
            if not args.core_stopped or not args.exclusive_directory_control:
                raise _UsageError(
                    "Restore requires explicit confirmation of both offline preconditions."
                )
            message = _run_restore(
                args.database,
                args.source,
                core_is_stopped=args.core_stopped,
                exclusive_directory_control=args.exclusive_directory_control,
            )
        else:  # pragma: no cover - required subparsers constrain this value
            raise _UsageError("Invalid command line. Use --help for usage.")
    except _UsageError as error:
        error_stream.write(f"{error}\n")
        return 2
    except _InputError as error:
        error_stream.write(f"{error}\n")
        return 2
    except PasswordPolicyError:
        error_stream.write("Password does not meet the minimum password policy.\n")
        return 1
    except AdministratorAlreadyInitializedError:
        error_stream.write("Administrator is already initialized.\n")
        return 1
    except AdministratorNotInitializedError:
        error_stream.write("Administrator is not initialized.\n")
        return 1
    except BackupDestinationExistsError:
        error_stream.write("Backup destination already exists; existing backups are never overwritten.\n")
        return 1
    except BackupDirectorySyncError:
        error_stream.write("Backup was created, but directory durability could not be confirmed.\n")
        return 1
    except OnlineBackupError:
        error_stream.write("Backup failed.\n")
        return 1
    except RestoreDirectorySyncError:
        error_stream.write(
            "Restore replacement completed, but directory durability could not be confirmed.\n"
        )
        return 1
    except RestoreError:
        error_stream.write("Restore failed; the target database was preserved.\n")
        return 1
    except CandidateValidationError:
        error_stream.write("Restore failed; the target database was preserved.\n")
        return 1
    except (OSError, sqlite3.Error):
        error_stream.write("Administrative operation failed.\n")
        return 1
    except Exception:
        # Do not print exception details: paths and third-party error messages
        # are not needed for the operator to see the command result.
        error_stream.write("Administrative operation failed.\n")
        return 1

    output_stream.write(f"{message}\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through module entrypoint
    raise SystemExit(main())


__all__ = ["main"]
