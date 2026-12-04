"""Prepare a verified ledger snapshot without changing the active data owner.

This is an offline preparation step, not a cutover mechanism. Writers must be
stopped before a snapshot can be used for cutover; otherwise it becomes stale.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import argparse
from contextlib import closing
from pathlib import Path
from .snapshot_publish import publish

_REQUIRED = {
    'entries': {'id', 'kind', 'amount_cents', 'entry_date', 'note', 'category',
                'source', 'created_at', 'updated_at', 'revision', 'voided',
                'payment_method', 'memo'},
    'drafts': {'id', 'request_id', 'body', 'source', 'status', 'created_at', 'expires_at', 'entry_id'},
    'audit': {'id', 'entry_id', 'operation', 'at', 'before_json', 'after_json'},
    'budgets': {'month', 'amount_cents', 'updated_at'},
}


def _inspect(db: sqlite3.Connection) -> dict[str, int]:
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('ledger integrity check failed')
    counts = {}
    for table, required in _REQUIRED.items():
        columns = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
        if not required <= columns:
            raise ValueError(f'ledger schema missing required columns: {table}')
        counts[table] = db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    return counts


def prepare_snapshot(source: str | Path, destination: str | Path) -> dict[str, int]:
    """Copy a consistent SQLite snapshot to a new path, never replacing a file."""
    source, destination = Path(source), Path(destination)
    if not source.is_file():
        raise ValueError('ledger source does not exist')
    if not destination.parent.is_dir():
        raise ValueError('destination directory does not exist')
    fd, temporary = tempfile.mkstemp(prefix='.ledger-import-', dir=destination.parent)
    os.close(fd)
    temp_path = Path(temporary)
    try:
        # URI read-only mode ensures an absent source cannot silently be created.
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as src:
            with closing(sqlite3.connect(temp_path)) as target:
                src.backup(target)
                counts = _inspect(target)
        os.chmod(temp_path, 0o600)
        # A hard link publishes atomically and fails if destination already exists.
        publish(temp_path, destination)
        return counts
    finally:
        temp_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', help='existing ledger SQLite database')
    parser.add_argument('destination', help='new SQLite database path; never overwritten')
    args = parser.parse_args()
    counts = prepare_snapshot(args.source, args.destination)
    print('Prepared ledger snapshot: ' + ', '.join(f'{name}={count}' for name, count in counts.items()))


if __name__ == '__main__':
    main()
