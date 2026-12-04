import sqlite3
import tempfile
import unittest
from pathlib import Path

from .ledger_migration import prepare_snapshot
from .local_ledger import LocalLedger


class LocalLedgerTests(unittest.TestCase):
    def test_voice_and_web_share_one_transactional_store(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = LocalLedger(Path(folder) / 'ledger.sqlite3', create=True)
            draft = ledger.voice({'action': 'draft', 'request_id': 'voice-1', 'entry': {
                'kind': 'expense', 'amount_cents': 12500, 'entry_date': '2020-01-01',
                'note': '午餐', 'category': '其他'}})
            self.assertEqual(ledger.web(query='start=2020-01-01&end=2020-01-01')['total_count'], 0)
            with self.assertRaises(ValueError):
                ledger.voice({'action': 'confirm', 'draft_id': draft['draft_id'], 'utterance': '好'})
            payload = {'action': 'confirm', 'draft_id': draft['draft_id'], 'utterance': '確認記帳'}
            first = ledger.voice(payload)
            self.assertEqual(first['entry_id'], ledger.voice(payload)['entry_id'])
            rows = ledger.web(query='start=2020-01-01&end=2020-01-01')
            self.assertEqual((rows['total_count'], rows['expense_cents']), (1, 12500))
            self.assertEqual(len(ledger.web({'action': 'audit', 'entry_id': first['entry_id']})['audit']), 1)
            self.assertTrue(ledger.download('backup').startswith(b'SQLite format 3\0'))
            self.assertIn('午餐', ledger.download('export').decode('utf-8-sig'))

    def test_snapshot_import_and_explicit_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'ha.sqlite3', Path(folder) / 'local.sqlite3'
            original = LocalLedger(source, create=True)
            self.assertEqual(source.stat().st_mode & 0o777, 0o600)
            original.web({'action': 'set_budget', 'month': '2020-01', 'amount_cents': 30000})
            prepare_snapshot(source, target)
            imported = LocalLedger(target)
            self.assertEqual(imported.web(query='start=2020-01-01&end=2020-01-31')['budget']['amount_cents'], 30000)
            with self.assertRaises(FileExistsError): LocalLedger(target, create=True)
            with self.assertRaises(ValueError): LocalLedger(Path(folder) / 'missing.sqlite3')
            broken = Path(folder) / 'broken.sqlite3'
            sqlite3.connect(broken).close()
            with self.assertRaises(ValueError): LocalLedger(broken)
