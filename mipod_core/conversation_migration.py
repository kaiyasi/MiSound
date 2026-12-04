"""Prepare a Core conversation database from an offline HA history response."""
import argparse
import json
import os
import tempfile
from pathlib import Path

from .local_conversations import LIMIT, LocalConversations
from .snapshot_publish import publish


def prepare(snapshot_path, destination):
    """Import once without replacing a destination or printing private content."""
    destination = Path(destination)
    with open(snapshot_path, 'rb') as source:
        raw = source.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('snapshot too large')
    snapshot = json.loads(raw)
    if not isinstance(snapshot, dict) or set(snapshot) != {'entries', 'limit'} or snapshot['limit'] != LIMIT:
        raise ValueError('invalid history response')
    with tempfile.TemporaryDirectory(prefix='.conversation-import-', dir=destination.parent) as directory:
        temporary = Path(directory) / 'history.sqlite3'
        store = LocalConversations(temporary, create=True)
        store.import_entries(snapshot['entries'])
        if store.list() != snapshot:
            raise ValueError('snapshot would change during import')
        publish(temporary, destination)
    return len(snapshot['entries'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', help='offline HA history API JSON')
    parser.add_argument('destination', help='new SQLite database path')
    args = parser.parse_args()
    count = prepare(args.snapshot, args.destination)
    print(f'Prepared {count} conversation records.')


if __name__ == '__main__':
    main()
