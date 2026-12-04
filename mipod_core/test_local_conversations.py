import tempfile
import unittest
import importlib.util
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from .local_conversations import LocalConversations, normalize_event


class LocalConversationsTest(unittest.TestCase):
    def test_event_semantics_match_existing_ha_owner(self):
        path = Path(__file__).parents[1] / 'deploy/voice-takeover/custom_components/mipod_voice/conversation.py'
        spec = importlib.util.spec_from_file_location('ha_conversation', path)
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        event = {'id': 'turn-1', 'status': 'speaking', 'heard': '你好\0', 'reply': '嗨', 'source': 'voice'}
        self.assertEqual(normalize_event(event), ha.normalize_event(event))
        with tempfile.TemporaryDirectory() as directory:
            store = LocalConversations(Path(directory) / 'history.sqlite3', create=True)
            store.write(event)
            actual = store.list()['entries']
            expected = ha.merge_event([], ha.normalize_event(event), actual[0]['created_at'])
            self.assertEqual(actual, expected)

    def test_import_update_retention_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite3'
            store = LocalConversations(path, create=True)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            store.import_entries([{'id': 'old', 'status': 'complete', 'heard': '你好', 'reply': '嗨',
                                   'created_at': 'before', 'updated_at': 'after'}])
            store.write({'id': 'old', 'status': 'processing', 'heard': 'late'})
            self.assertEqual(store.list()['entries'][0]['heard'], '你好')
            with self.assertRaises(ValueError):
                store.import_entries([])
            for i in range(100):
                store.write({'id': str(i), 'status': 'processing', 'heard': str(i)})
            rows = store.list()['entries']
            self.assertEqual(len(rows), 100)
            self.assertEqual(rows[0]['id'], '0')
            store.write({'id': '0', 'status': 'complete', 'reply': '完成'})
            reopened = LocalConversations(path)
            self.assertEqual(reopened.list()['entries'][0]['reply'], '完成')
            reopened.delete('0')
            self.assertEqual(len(reopened.list()['entries']), 99)
            with self.assertRaises(FileExistsError):
                LocalConversations(path, create=True)

    def test_rejects_invalid_snapshot_without_partial_import(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalConversations(Path(directory) / 'history.sqlite3', create=True)
            row = {'id': 'same', 'status': 'complete', 'created_at': 'a', 'updated_at': 'b'}
            with self.assertRaises(ValueError):
                store.import_entries([row, row])
            self.assertEqual(store.list()['entries'], [])
            with self.assertRaises(ValueError):
                normalize_event({'id': 'a', 'status': []})
            store.import_entries([])
            with self.assertRaises(ValueError):
                store.import_entries([])

    def test_deleted_conversation_cannot_be_resurrected_by_late_events(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite3'
            store = LocalConversations(path, create=True)
            store.write({'id':'turn', 'status':'processing', 'heard':'private'})
            store.delete('turn')
            reopened = LocalConversations(path)
            self.assertEqual(reopened.write({'id':'turn', 'status':'complete', 'reply':'late'}), {'ok':True})
            self.assertEqual(reopened.list()['entries'], [])
            reopened.write({'id':'other', 'status':'complete', 'reply':'kept'})
            self.assertEqual([row['id'] for row in reopened.list()['entries']], ['other'])

    def test_older_prepared_database_is_upgraded_and_deletion_prevents_import(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite3'
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('CREATE TABLE conversations (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, body TEXT NOT NULL)')
                db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            store = LocalConversations(path)
            store.delete('deleted')
            with self.assertRaises(ValueError):
                store.import_entries([{'id':'deleted','status':'complete','created_at':'a','updated_at':'b'}])
            self.assertEqual(store.list()['entries'], [])

    def test_duplicate_delivery_does_not_change_last_update(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalConversations(Path(directory) / 'history.sqlite3', create=True)
            event = {'id':'turn', 'status':'complete', 'reply':'answer', 'client_time':'timestamp'}
            store.write(event)
            first = store.list()
            store.write(event)
            self.assertEqual(store.list(), first)

    def test_clear_prevents_late_updates_to_cleared_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.sqlite3'
            store = LocalConversations(path, create=True)
            for identity in ('first', 'second'):
                store.write({'id':identity, 'status':'processing', 'heard':'private'})
            self.assertEqual(store.clear(), {'ok':True})
            store = LocalConversations(path)
            store.write({'id':'first', 'status':'complete', 'reply':'late'})
            store.write({'id':'new', 'status':'complete', 'reply':'new'})
            self.assertEqual([row['id'] for row in store.list()['entries']], ['new'])

    def test_delete_racing_with_event_never_restores_deleted_record(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalConversations(Path(directory) / 'history.sqlite3', create=True)
            for i in range(20):
                identity = f'turn-{i}'
                store.write({'id':identity, 'status':'processing'})
                with ThreadPoolExecutor(max_workers=2) as executor:
                    tasks = [executor.submit(store.delete, identity),
                             executor.submit(store.write, {'id':identity,'status':'complete','reply':'late'})]
                    for task in tasks:
                        task.result()
                self.assertNotIn(identity, [row['id'] for row in store.list()['entries']])


if __name__ == '__main__':
    unittest.main()
