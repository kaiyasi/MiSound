"""Safely restore a standalone SQLite backup into an existing database file.

The operator must stop MiPod Core and retain exclusive control of the source
and destination directories for the entire call. That includes preventing any
process from opening the target database or creating/replacing either file's
SQLite sidecars. These are operational preconditions; this module cannot
reliably discover another process or prevent an administrator from violating
them.

The source must be a closed, standalone backup. It is validated with SQLite's
read-only immutable mode, copied with SQLite's online backup API into a 0600
temporary file in the destination directory, stripped of sessions, validated
again, and atomically renamed over the target. The source and target are never
modified before the rename. Target ``-wal``, ``-shm``, and ``-journal`` files
are never moved or deleted; their presence aborts the restore.

Crash durability is limited to the guarantees provided by SQLite, the local
filesystem, and ``fsync``. A crash before replacement leaves the old target in
place, though it can leave an orphaned temporary file. A failure syncing the
destination directory occurs after replacement: the new target is visible,
but its rename may not survive a sudden power loss. Concurrent access outside
the stated operator preconditions cannot be made safe by these path checks.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .candidate_validation import (
    SIDECAR_SUFFIXES,
    CandidatePath,
    CandidateValidationResult,
    validate_candidate,
)


class RestoreError(Exception):
    """Base class for restoration failures."""


class RestorePreconditionError(RestoreError):
    """An explicit operator precondition was not confirmed."""


class RestorePathError(RestoreError):
    """The source or target path is not a suitable database file."""


class RestoreTargetSidecarError(RestoreError):
    """One or more target SQLite sidecars exist and must be handled by SQLite."""

    def __init__(self, target: Path, sidecars: tuple[str, ...]) -> None:
        self.target = target
        self.sidecars = sidecars
        names = ", ".join(sidecars)
        super().__init__(f"SQLite sidecars exist beside target: {names}")


class RestoreTargetChangedError(RestoreError):
    """The target file identity changed while restoration was staged."""


class RestoreFilesystemError(RestoreError):
    """A filesystem operation failed before replacement."""


class RestoreDatabaseError(RestoreError):
    """SQLite could not produce or sanitize the staged database."""


class RestoreDirectorySyncError(RestoreError):
    """Replacement succeeded, but syncing the destination directory failed.

    ``replacement_performed`` is always true for this exception. The target
    already names the restored database; crash durability of that rename is
    uncertain and the caller must not assume the previous target remains.
    """

    replacement_performed = True

    def __init__(self, target: Path) -> None:
        self.target = target
        super().__init__(
            "Database replacement completed, but destination directory fsync "
            "failed; the rename may not survive a sudden power loss"
        )


@dataclass(frozen=True)
class RestoreResult:
    """Summary of a completed restore."""

    source: Path
    target: Path
    user_version: int
    sessions_cleared: bool


_Identity = tuple[int, int]


def _path(value: CandidatePath, label: str) -> Path:
    try:
        raw_path = os.fspath(value)
    except (TypeError, ValueError) as error:
        raise RestorePathError(f"{label} must be a filesystem path") from error
    if not isinstance(raw_path, str):
        raise RestorePathError(f"{label} must be a text filesystem path")
    try:
        return Path(os.path.abspath(raw_path))
    except (OSError, TypeError, ValueError) as error:
        raise RestorePathError(f"{label} cannot be normalized") from error


def _regular_file_identity(path: Path, label: str) -> _Identity:
    try:
        metadata = os.lstat(path)
    except OSError as error:
        raise RestorePathError(f"{label} cannot be inspected") from error
    if stat.S_ISLNK(metadata.st_mode):
        raise RestorePathError(f"{label} must not be a symbolic link")
    if not stat.S_ISREG(metadata.st_mode):
        raise RestorePathError(f"{label} must be a regular file")
    return metadata.st_dev, metadata.st_ino


def _sidecars(path: Path) -> tuple[str, ...]:
    found = []
    for suffix in SIDECAR_SUFFIXES:
        if os.path.lexists(Path(f"{path}{suffix}")):
            found.append(suffix)
    return tuple(found)


def _reject_target_sidecars(target: Path) -> None:
    found = _sidecars(target)
    if found:
        raise RestoreTargetSidecarError(target, found)


def _readonly_immutable_connection(source: Path) -> sqlite3.Connection:
    try:
        uri = f"{source.as_uri()}?mode=ro&immutable=1"
        return sqlite3.connect(uri, uri=True, timeout=0)
    except (OSError, ValueError, sqlite3.Error) as error:
        raise RestoreDatabaseError("Validated source could not be opened") from error


def _fsync_file(path: Path) -> None:
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY)
        os.fsync(descriptor)
    except OSError as error:
        raise RestoreFilesystemError("Staged database could not be fsynced") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = -1
    try:
        descriptor = os.open(directory, flags)
        os.fsync(descriptor)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _copy_and_clear_sessions(source: Path, staged: Path) -> None:
    source_connection = _readonly_immutable_connection(source)
    stage_connection: sqlite3.Connection | None = None
    try:
        stage_connection = sqlite3.connect(staged, timeout=0)
        source_connection.backup(stage_connection)

        # Backups can preserve a source's persistent WAL setting. Make the
        # temporary database self-contained before validating it as a file.
        journal_mode = stage_connection.execute("PRAGMA journal_mode=DELETE").fetchone()
        if journal_mode is None or str(journal_mode[0]).lower() != "delete":
            raise RestoreDatabaseError("Staged database could not leave WAL mode")

        stage_connection.execute("BEGIN IMMEDIATE")
        try:
            stage_connection.execute("DELETE FROM sessions")
            stage_connection.commit()
        except sqlite3.Error:
            stage_connection.rollback()
            raise
    except RestoreDatabaseError:
        raise
    except sqlite3.Error as error:
        raise RestoreDatabaseError("SQLite could not stage or clear the backup") from error
    finally:
        if stage_connection is not None:
            stage_connection.close()
        source_connection.close()


def _remove_stage(staged: Path | None) -> None:
    if staged is None:
        return
    for suffix in (*SIDECAR_SUFFIXES, ""):
        try:
            os.unlink(Path(f"{staged}{suffix}"))
        except FileNotFoundError:
            pass
        except OSError:
            # Cleanup must not hide the primary failure. The stage is created
            # with mode 0600, in the operator-controlled destination directory.
            pass


def restore_database(
    source: CandidatePath,
    target: CandidatePath,
    *,
    minimum_user_version: int,
    maximum_user_version: int,
    core_is_stopped: bool,
    exclusive_directory_control: bool,
) -> RestoreResult:
    """Restore ``source`` over the existing ``target`` database.

    The caller must explicitly confirm that Core is stopped and that it has
    exclusive control over both containing directories for this entire call.
    This is required because an uncoordinated writer could invalidate candidate
    validation, create a target sidecar, or race the final path identity check.

    The source and target must be distinct regular, non-symlink files. Source
    and staged files are checked with :func:`validate_candidate` against the
    supplied inclusive schema range. A target sidecar or a changed target
    inode aborts before replacement. Only the target main database path is
    replaced; target sidecars are never moved or deleted.

    Raises :class:`RestoreDirectorySyncError` only after atomic replacement
    succeeded but syncing the containing directory failed. Every other raised
    error occurs before replacement, leaving both source and target untouched.
    """

    if core_is_stopped is not True:
        raise RestorePreconditionError("Operator must confirm that Core is stopped")
    if exclusive_directory_control is not True:
        raise RestorePreconditionError(
            "Operator must confirm exclusive control of source and destination directories"
        )

    source_path = _path(source, "Source")
    target_path = _path(target, "Target")
    source_identity = _regular_file_identity(source_path, "Source")
    target_identity = _regular_file_identity(target_path, "Target")
    if source_identity == target_identity:
        raise RestorePathError("Source and target must be distinct files")

    _reject_target_sidecars(target_path)
    validated_source: CandidateValidationResult = validate_candidate(
        source_path,
        minimum_user_version=minimum_user_version,
        maximum_user_version=maximum_user_version,
    )
    if _regular_file_identity(source_path, "Source") != source_identity:
        raise RestorePathError("Source file identity changed during validation")

    staged: Path | None = None
    replaced = False
    try:
        descriptor = -1
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{target_path.name}.restore-",
                suffix=".tmp",
                dir=target_path.parent,
            )
            staged = Path(temporary_name)
            os.fchmod(descriptor, 0o600)
        except OSError as error:
            raise RestoreFilesystemError("Could not create a same-directory stage file") from error
        finally:
            if descriptor >= 0:
                os.close(descriptor)

        if _regular_file_identity(source_path, "Source") != source_identity:
            raise RestorePathError("Source file identity changed before SQLite backup")
        _copy_and_clear_sessions(source_path, staged)

        # SQLite must not have changed the stage mode; enforce the backup
        # permission immediately before validating and persisting its bytes.
        try:
            os.chmod(staged, 0o600, follow_symlinks=False)
        except OSError as error:
            raise RestoreFilesystemError("Staged database permissions could not be set") from error

        validate_candidate(
            staged,
            minimum_user_version=minimum_user_version,
            maximum_user_version=maximum_user_version,
        )
        _fsync_file(staged)

        # Check target sidecars and identity again immediately before replace.
        _reject_target_sidecars(target_path)
        if _regular_file_identity(target_path, "Target") != target_identity:
            raise RestoreTargetChangedError("Target file identity changed during restoration")

        try:
            os.replace(staged, target_path)
            replaced = True
        except OSError as error:
            raise RestoreFilesystemError("Atomic target replacement failed") from error

        try:
            _fsync_directory(target_path.parent)
        except OSError as error:
            raise RestoreDirectorySyncError(target_path) from error

        return RestoreResult(
            source=validated_source.path,
            target=target_path,
            user_version=validated_source.user_version,
            sessions_cleared=True,
        )
    finally:
        if not replaced:
            _remove_stage(staged)


__all__ = [
    "RestoreDatabaseError",
    "RestoreDirectorySyncError",
    "RestoreError",
    "RestoreFilesystemError",
    "RestorePathError",
    "RestorePreconditionError",
    "RestoreResult",
    "RestoreTargetChangedError",
    "RestoreTargetSidecarError",
    "restore_database",
]
