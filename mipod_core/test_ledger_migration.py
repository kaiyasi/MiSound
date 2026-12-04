import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .ledger_migration import prepare_snapshot

class LedgerMigrationTests(unittest.TestCase):
    def test_snapshot_preserves_records_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source.sqlite3', Path(folder) / 'target.sqlite3'
            with closing(sqlite3.connect(source)) as db, db:
                db.executescript('''
                    CREATE TABLE entries(id,kind,amount_cents,entry_date,note,category,source,created_at,updated_at,revision,voided,payment_method,memo);
                    CREATE TABLE drafts(id,request_id,body,source,status,created_at,expires_at,entry_id);
                    CREATE TABLE audit(id,entry_id,operation,at,before_json,after_json);
                    CREATE TABLE budgets(month,amount_cents,updated_at);
                    INSERT INTO entries(id,note,amount_cents) VALUES('1','午餐',12000);
                    INSERT INTO drafts(id) VALUES('1');
                    INSERT INTO audit(id) VALUES(1);
                ''')
            counts = prepare_snapshot(source, target)
            self.assertEqual(counts, {'entries': 1, 'drafts': 1, 'audit': 1, 'budgets': 0})
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with closing(sqlite3.connect(target)) as db:
                self.assertEqual(db.execute('SELECT note, amount_cents FROM entries').fetchone(), ('午餐', 12000))
            with self.assertRaises(FileExistsError):
                prepare_snapshot(source, target)
            self.assertEqual(list(Path(folder).glob('.ledger-import-*')), [])

    def test_invalid_or_missing_source_is_not_published(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source.sqlite3', Path(folder) / 'target.sqlite3'
            with self.assertRaises(ValueError): prepare_snapshot(source, target)
            sqlite3.connect(source).close()
            with self.assertRaises(ValueError): prepare_snapshot(source, target)
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(folder).glob('.ledger-import-*')), [])

    def test_command_prepares_snapshot_and_refuses_existing_destination(self):
        with tempfile.TemporaryDirectory() as folder:
            from .local_ledger import LocalLedger
            source, target = Path(folder) / 'source.sqlite3', Path(folder) / 'target.sqlite3'
            LocalLedger(source, create=True)
            command = [sys.executable, '-m', 'mipod_core.ledger_migration', str(source), str(target)]
            first = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn('entries=0', first.stdout)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            before = target.read_bytes()
            second = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(target.read_bytes(), before)
