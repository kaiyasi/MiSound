"""Create a sanitized SQLite online backup in a protected directory.

The caller supplies an already trusted, dedicated backup directory and keeps
exclusive control of that directory while this function runs. The directory is
set to mode 0700 and the completed backup is published with mode 0600. The
caller remains responsible for choosing a destination outside the live data
volume and for storing and retaining backups safely.

The SQLite backup API provides a consistent snapshot while the live database
is in use. This module removes sessions from that snapshot, validates it as a
closed standalone candidate, and never replaces an existing destination. It
does not provide a network endpoint, scheduling, retention, or protection from
an untrusted process that can race filesystem operations in the backup
directory. Sustained writes may prolong backup completion according to
SQLite's online-backup behavior. Durability is bounded by SQLite and the
destination filesystem.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from .candidate_validation import CandidateValidationError, validate_candidate


BackupPath: TypeAlias = str | os.PathLike[str]
_BACKUP_PAGES = 128
_BACKUP_SLEEP_SECONDS = 0.01
_MAX_SQLITE_USER_VERSION = (1 << 31) - 1
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class OnlineBackupError(Exception):
    """Base class for online backup failures."""


class BackupPathError(OnlineBackupError):
    """The requested destination or its directory is not suitable."""


class BackupDestinationExistsError(OnlineBackupError):
    """The destination already exists and will not be replaced."""


class BackupFilesystemError(OnlineBackupError):
    """A filesystem operation failed before the backup was published."""


class BackupDatabaseError(OnlineBackupError):
    """SQLite could not produce or validate the sanitized snapshot."""


class BackupDirectorySyncError(OnlineBackupError):
    """The backup was published, but syncing its directory failed.

    ``backup_created`` is true: the destination already names the completed
    backup, but a sudden power loss may lose the directory entry.
    """

    backup_created = True

    def __init__(self, destination: Path) -> None:
        self.destination = destination
        super().__init__(
            "Backup was created, but syncing its directory failed; the directory "
            "entry may not survive a sudden power loss"
        )


class BackupCleanupError(OnlineBackupError):
    """A temporary file or directory descriptor could not be cleaned up."""

    def __init__(self, destination: Path, *, backup_created: bool) -> None:
        self.destination = destination
        self.backup_created = backup_created
        super().__init__("A temporary backup resource could not be cleaned up")


@dataclass(frozen=True)
class OnlineBackupResult:
    """Summary of a completed backup."""

    destination: Path
    user_version: int
    sessions_cleared: bool


def _destination_path(value: BackupPath) -> Path:
    try:
        raw_path = os.fspath(value)
    except (TypeError, ValueError) as error:
        raise BackupPathError("Destination must be a filesystem path") from error
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise BackupPathError("Destination must be a valid, non-empty text path")

    try:
        path = Path(os.path.abspath(raw_path))
    except (OSError, TypeError, ValueError) as error:
        raise BackupPathError("Destination path cannot be normalized") from error
    if path.name in {"", ".", ".."}:
        raise BackupPathError("Destination must name a file")
    return path


def _inspect_directory(directory: Path) -> tuple[int, int]:
    try:
        metadata = os.lstat(directory)
    except (OSError, ValueError) as error:
        raise BackupPathError("Backup directory does not exist or cannot be inspected") from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise BackupPathError("Backup destination parent must be a real directory")
    return metadata.st_dev, metadata.st_ino


def _open_protected_directory(directory: Path, identity: tuple[int, int]) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        descriptor = os.open(directory, flags)
        metadata = os.fstat(descriptor)
        if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != identity:
            raise BackupPathError("Backup directory changed while it was being opened")
        os.fchmod(descriptor, 0o700)
        if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o700:
            raise BackupFilesystemError("Backup directory permissions could not be secured")
        return descriptor
    except OnlineBackupError:
        if descriptor >= 0:
            os.close(descriptor)
        raise
    except OSError as error:
        if descriptor >= 0:
            os.close(descriptor)
        raise BackupFilesystemError("Backup directory could not be secured") from error


def _ensure_directory_identity(directory: Path, identity: tuple[int, int]) -> None:
    if _inspect_directory(directory) != identity:
        raise BackupPathError("Backup directory changed during backup creation")


def _remove_temporary_files(path: Path) -> bool:
    failed = False
    for suffix in (*_SIDECAR_SUFFIXES, ""):
        try:
            os.unlink(Path(f"{path}{suffix}"))
        except FileNotFoundError:
            pass
        except OSError:
            failed = True
    return failed


def _sync_file(path: Path) -> None:
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise BackupFilesystemError("Staged backup is not a regular file")
        os.fsync(descriptor)
    except OnlineBackupError:
        raise
    except OSError as error:
        raise BackupFilesystemError("Staged backup could not be synced") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _copy_and_clear_sessions(source: sqlite3.Connection, staged: Path) -> int:
    target: sqlite3.Connection | None = None
    try:
        target = sqlite3.connect(staged, timeout=30)
        source.backup(target, pages=_BACKUP_PAGES, sleep=_BACKUP_SLEEP_SECONDS)

        # A source connection may use WAL. The staged file must be standalone
        # after its connection closes, as required by candidate validation and
        # restore.
        journal_mode = target.execute("PRAGMA journal_mode = DELETE").fetchone()
        if journal_mode is None or str(journal_mode[0]).lower() != "delete":
            raise BackupDatabaseError("Staged database could not leave WAL mode")

        version_row = target.execute("PRAGMA user_version").fetchone()
        if version_row is None:
            raise BackupDatabaseError("SQLite did not return user_version")
        user_version = int(version_row[0])
        if not 0 <= user_version <= _MAX_SQLITE_USER_VERSION:
            raise BackupDatabaseError("SQLite returned an invalid user_version")

        target.execute("BEGIN IMMEDIATE")
        try:
            target.execute("DELETE FROM sessions")
            remaining = target.execute("SELECT COUNT(*) FROM sessions").fetchone()
            if remaining is None or int(remaining[0]) != 0:
                raise BackupDatabaseError("Sessions could not be removed from the backup")
            target.commit()
        except BaseException:
            if target.in_transaction:
                target.rollback()
            raise

        return user_version
    except BackupDatabaseError:
        raise
    except sqlite3.Error as error:
        raise BackupDatabaseError("SQLite could not create or sanitize the backup") from error
    finally:
        if target is not None:
            target.close()


def create_online_backup(
    source: sqlite3.Connection,
    destination: BackupPath,
) -> OnlineBackupResult:
    """Write a consistent, session-free backup to a new destination file.

    ``source`` remains owned and open by the caller. SQLite's online backup API
    snapshots its committed state while concurrent writers may continue. The
    destination's parent must already exist, be a dedicated trusted directory,
    and remain under the caller's exclusive control during this operation. Its
    mode is set to 0700. The destination must not already exist; its completed
    file is published atomically without replacement and has mode 0600.

    The function verifies SQLite integrity and schema-version metadata using
    :func:`validate_candidate` before publication. It removes all rows from the
    backup's ``sessions`` table without modifying the live database. It does
    not create missing directories or determine whether the caller chose a
    location outside the live data volume.
    """

    if not isinstance(source, sqlite3.Connection):
        raise TypeError("source must be an open sqlite3.Connection")
    try:
        source.execute("PRAGMA schema_version").fetchone()
    except sqlite3.Error as error:
        raise TypeError("source must be an open sqlite3.Connection") from error

    destination_path = _destination_path(destination)
    directory = destination_path.parent
    directory_identity = _inspect_directory(directory)

    try:
        if os.path.lexists(destination_path):
            raise BackupDestinationExistsError("Backup destination already exists")
    except (OSError, ValueError) as error:
        raise BackupPathError("Backup destination cannot be inspected") from error

    directory_descriptor = _open_protected_directory(directory, directory_identity)
    staged: Path | None = None
    published = False
    cleanup_failed = False
    operation_error: BaseException | None = None
    operation_traceback = None
    result: OnlineBackupResult | None = None
    try:
        _ensure_directory_identity(directory, directory_identity)
        descriptor = -1
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{destination_path.name}.",
                suffix=".tmp",
                dir=directory,
            )
            staged = Path(temporary_name)
            os.fchmod(descriptor, 0o600)
        except OSError as error:
            raise BackupFilesystemError("Could not create a protected temporary backup") from error
        finally:
            if descriptor >= 0:
                os.close(descriptor)

        user_version = _copy_and_clear_sessions(source, staged)

        try:
            os.chmod(staged, 0o600, follow_symlinks=False)
        except OSError as error:
            raise BackupFilesystemError("Staged backup permissions could not be set") from error

        try:
            validate_candidate(
                staged,
                minimum_user_version=0,
                maximum_user_version=_MAX_SQLITE_USER_VERSION,
            )
        except CandidateValidationError as error:
            raise BackupDatabaseError("Staged backup failed candidate validation") from error

        _sync_file(staged)
        _ensure_directory_identity(directory, directory_identity)
        try:
            os.link(staged, destination_path, follow_symlinks=False)
        except FileExistsError as error:
            raise BackupDestinationExistsError(
                "Backup destination appeared during backup creation"
            ) from error
        except OSError as error:
            raise BackupFilesystemError("Completed backup could not be published") from error
        published = True

        try:
            os.fsync(directory_descriptor)
        except OSError as error:
            raise BackupDirectorySyncError(destination_path) from error

        result = OnlineBackupResult(destination_path, user_version, True)
    except BaseException as error:
        operation_error = error
        operation_traceback = error.__traceback__
    finally:
        if staged is not None:
            cleanup_failed = _remove_temporary_files(staged)
        try:
            os.close(directory_descriptor)
        except OSError:
            cleanup_failed = True

    if operation_error is not None:
        if cleanup_failed:
            add_note = getattr(operation_error, "add_note", None)
            if add_note is not None:
                add_note("A temporary backup resource could not be cleaned up")
        raise operation_error.with_traceback(operation_traceback)
    if cleanup_failed:
        raise BackupCleanupError(destination_path, backup_created=published)
    if result is None:
        raise BackupFilesystemError("Backup operation ended without a result")
    return result


__all__ = [
    "BackupCleanupError",
    "BackupDatabaseError",
    "BackupDestinationExistsError",
    "BackupDirectorySyncError",
    "BackupFilesystemError",
    "BackupPathError",
    "OnlineBackupError",
    "OnlineBackupResult",
    "create_online_backup",
]
