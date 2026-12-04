"""Read-only validation for a closed, standalone SQLite backup candidate.

The operator must control concurrent access to the candidate and its containing
directory for the entire call. In particular, no process may write, replace, or
create sidecars for the candidate while validation runs. This module rejects
present ``-wal``, ``-shm``, and ``-journal`` sidecars and opens the database with
SQLite's read-only, immutable URI flags. It never repairs, checkpoints, or
otherwise writes the candidate or its sidecars.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple, Union


SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class CandidateValidationError(Exception):
    """Base class for an explicit candidate validation failure."""


class CandidatePathError(CandidateValidationError):
    """The candidate path cannot be inspected."""


class CandidateNotFoundError(CandidateValidationError):
    """The candidate does not exist."""


class CandidateSymlinkError(CandidateValidationError):
    """The candidate is a symbolic link."""


class CandidateNotRegularFileError(CandidateValidationError):
    """The candidate is not a regular file."""


class CandidateSidecarError(CandidateValidationError):
    """One or more SQLite sidecars exist beside the candidate."""

    def __init__(self, candidate: Path, sidecars: Tuple[str, ...]) -> None:
        self.candidate = candidate
        self.sidecars = sidecars
        names = ", ".join(sidecars)
        super().__init__(f"SQLite sidecars exist for candidate: {names}")


class CandidateCorruptDatabaseError(CandidateValidationError):
    """SQLite could not read the database or integrity_check failed."""


class CandidateDatabaseAccessError(CandidateValidationError):
    """SQLite could not access the candidate in read-only mode."""


class CandidateUnsupportedSchemaVersionError(CandidateValidationError):
    """The database user_version is outside the caller's supported range."""

    def __init__(self, user_version: int, minimum: int, maximum: int) -> None:
        self.user_version = user_version
        self.minimum = minimum
        self.maximum = maximum
        super().__init__(
            f"SQLite user_version {user_version} is outside supported range "
            f"{minimum}..{maximum}"
        )


class CandidateMissingSessionsTableError(CandidateValidationError):
    """The candidate does not contain the required sessions table."""


@dataclass(frozen=True)
class CandidateValidationResult:
    """Summary of a candidate that passed all validation checks."""

    path: Path
    user_version: int
    integrity_check: str


CandidatePath = Union[str, os.PathLike]


def _candidate_path(candidate: CandidatePath) -> Path:
    try:
        raw_path = os.fspath(candidate)
    except (TypeError, ValueError) as error:
        raise CandidatePathError("Candidate path must be a filesystem path") from error

    if not isinstance(raw_path, str):
        raise CandidatePathError("Candidate path must be a text filesystem path")

    try:
        return Path(os.path.abspath(raw_path))
    except (OSError, TypeError, ValueError) as error:
        raise CandidatePathError("Candidate path cannot be normalized") from error


def _sidecars(candidate: Path) -> Tuple[str, ...]:
    found = []
    for suffix in SIDECAR_SUFFIXES:
        sidecar = Path(f"{candidate}{suffix}")
        try:
            exists = os.path.lexists(sidecar)
        except OSError as error:
            raise CandidatePathError("Candidate sidecars cannot be inspected") from error
        if exists:
            found.append(suffix)
    return tuple(found)


def _raise_if_sidecars_exist(candidate: Path) -> None:
    found = _sidecars(candidate)
    if found:
        raise CandidateSidecarError(candidate, found)


def _check_candidate_file(candidate: Path) -> None:
    try:
        metadata = os.lstat(candidate)
    except FileNotFoundError as error:
        raise CandidateNotFoundError("Candidate does not exist") from error
    except OSError as error:
        raise CandidatePathError("Candidate cannot be inspected") from error

    if stat.S_ISLNK(metadata.st_mode):
        raise CandidateSymlinkError("Candidate must not be a symbolic link")
    if not stat.S_ISREG(metadata.st_mode):
        raise CandidateNotRegularFileError("Candidate must be a regular file")


def _sqlite_failure(error: sqlite3.Error) -> CandidateValidationError:
    if isinstance(error, sqlite3.DatabaseError):
        return CandidateCorruptDatabaseError("Candidate is not a valid SQLite database")
    return CandidateDatabaseAccessError("Candidate could not be read by SQLite")


def validate_candidate(
    candidate: CandidatePath,
    *,
    minimum_user_version: int,
    maximum_user_version: int,
) -> CandidateValidationResult:
    """Validate a closed standalone SQLite backup without changing any files.

    The caller must supply the supported inclusive ``PRAGMA user_version``
    range and must ensure exclusive control over concurrent access to the
    candidate path for the duration of this call. The routine rejects any
    existing SQLite sidecar, then reads the candidate through a read-only,
    immutable SQLite URI.

    Raises a ``CandidateValidationError`` subclass for path, sidecar, database,
    schema-version, or required-table failures. Invalid supported-range
    arguments raise ``ValueError`` before the candidate is accessed.
    """

    if (
        type(minimum_user_version) is not int
        or type(maximum_user_version) is not int
        or minimum_user_version < 0
        or maximum_user_version < minimum_user_version
    ):
        raise ValueError("Supported user_version range must be nonnegative and ordered")

    path = _candidate_path(candidate)
    _check_candidate_file(path)
    _raise_if_sidecars_exist(path)

    try:
        database_uri = f"{path.as_uri()}?mode=ro&immutable=1"
    except (OSError, ValueError) as error:
        raise CandidatePathError("Candidate path cannot be represented as a SQLite URI") from error

    try:
        connection = sqlite3.connect(database_uri, uri=True, timeout=0)
    except sqlite3.Error as error:
        raise _sqlite_failure(error) from error

    try:
        try:
            integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.Error as error:
            raise _sqlite_failure(error) from error

        if len(integrity_rows) != 1 or integrity_rows[0][0] != "ok":
            details = "; ".join(str(row[0]) for row in integrity_rows) or "no result"
            raise CandidateCorruptDatabaseError(
                f"SQLite integrity_check failed: {details}"
            )

        try:
            version_row = connection.execute("PRAGMA user_version").fetchone()
        except sqlite3.Error as error:
            raise _sqlite_failure(error) from error

        if version_row is None:
            raise CandidateCorruptDatabaseError("SQLite user_version returned no value")
        user_version = int(version_row[0])
        if not minimum_user_version <= user_version <= maximum_user_version:
            raise CandidateUnsupportedSchemaVersionError(
                user_version, minimum_user_version, maximum_user_version
            )

        try:
            sessions_row = connection.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = ? COLLATE NOCASE LIMIT 1",
                ("sessions",),
            ).fetchone()
        except sqlite3.Error as error:
            raise _sqlite_failure(error) from error

        if sessions_row is None:
            raise CandidateMissingSessionsTableError(
                "Candidate is missing the required sessions table"
            )
    finally:
        connection.close()

    _raise_if_sidecars_exist(path)
    return CandidateValidationResult(path, user_version, "ok")
