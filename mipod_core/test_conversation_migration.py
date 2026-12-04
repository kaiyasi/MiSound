import json
import tempfile
import unittest
from pathlib import Path

from .conversation_migration import prepare
from .local_conversations import LocalConversations


class ConversationMigrationTest(unittest.TestCase):
    def test_exact_import_and_existing_destination_protection(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'snapshot.json'
            target = Path(directory) / 'history.sqlite3'
            row = {'id': 'one', 'status': 'complete', 'heard': '你好', 'reply': '嗨',
                   'error': '', 'client_time': '', 'source': 'voice', 'created_at': 'a', 'updated_at': 'b'}
            snapshot = {'entries': [row], 'limit': 100}
            source.write_text(json.dumps(snapshot), encoding='utf-8')
            self.assertEqual(prepare(source, target), 1)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(LocalConversations(target).list(), snapshot)
            with self.assertRaises(FileExistsError):
                prepare(source, target)
            self.assertEqual(LocalConversations(target).list(), snapshot)

    def test_rejects_lossy_snapshot_without_publishing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'snapshot.json'
            target = Path(directory) / 'history.sqlite3'
            source.write_text(json.dumps({'entries': [{'id': 'x', 'status': 'complete', 'created_at': 'a', 'updated_at': 'b'}], 'limit': 100}))
            with self.assertRaises(ValueError):
                prepare(source, target)
            self.assertFalse(target.exists())
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ['snapshot.json'])
