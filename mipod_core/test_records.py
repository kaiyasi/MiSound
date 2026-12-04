import unittest
from unittest.mock import patch
from .records import normalize_ledger, ledger_query, ledger, conversations

class RecordsTests(unittest.TestCase):
    def test_revision_required_for_changes_and_integer_amount(self):
        valid={'action':'save','request_id':'request-1','entry':{'operation':'void','target_id':'entry1','target_revision':2}}
        self.assertEqual(normalize_ledger(valid),valid)
        for change in ({'target_revision':True},{'target_revision':0},{'target_id':'latest/url'}):
            with self.assertRaises(ValueError):normalize_ledger({**valid,'entry':{**valid['entry'],**change}})
        with self.assertRaises(ValueError):normalize_ledger({'action':'save','request_id':'x','entry':{'operation':'amend','target_id':'entry1'}})
        body={'kind':'expense','amount_cents':12001,'entry_date':'2026-10-01','note':'午餐','category':'餐飲','payment_method':'現金','memo':''}
        self.assertEqual(normalize_ledger({'action':'save','request_id':'a','entry':body})['entry']['amount_cents'],12001)
        for value in (True,1.5,-1,100000001):
            with self.assertRaises(ValueError):normalize_ledger({'action':'save','request_id':'a','entry':{**body,'amount_cents':value}})
    def test_action_allowlist_and_query(self):
        for body in ([],{}, {'action':[]},{'action':'shell'},{'action':'set_budget','month':'2026-13','amount_cents':1},{'action':'confirm','draft_id':'a','source':'voice'}):
            with self.assertRaises(ValueError):normalize_ledger(body)
        self.assertEqual(ledger_query('q=%E5%8D%88%E9%A4%90&offset=0&limit=100'),'q=%E5%8D%88%E9%A4%90&offset=0&limit=100')
        for query in ('url=http://elsewhere','limit=201','offset=-1','q=a&q=b'):
            with self.assertRaises(ValueError):ledger_query(query)
    @patch('mipod_core.records._request')
    def test_fixed_destinations_and_snapshot_failure(self, request):
        request.return_value=(200,{'entries':[]})
        self.assertEqual(conversations()[0],200)
        request.assert_called_with('/api/mipod_voice/conversations')
        conversations({'id':'turn-1'})
        request.assert_called_with('/api/mipod_voice/conversations',{'id':'turn-1'},method='DELETE')
        self.assertEqual(ledger()[0],503)
        request.return_value=(200,{'ok':True,'entries':[]})
        self.assertEqual(ledger(query='q=a%26b')[0],200)
        request.assert_called_with('/api/mipod_voice/ledger?q=a%26b',None)

    @patch('mipod_core.records._request')
    def test_download_fixed_path_and_sqlite_signature(self, request):
        from .records import ledger_download
        request.return_value=(200,b'SQLite format 3\0rest')
        self.assertEqual(ledger_download('backup')[0],200)
        request.assert_called_once_with('/api/mipod_voice/ledger/backup',raw=True)
        request.return_value=(200,b'<html>login</html>')
        self.assertEqual(ledger_download('backup')[0],503)
        with self.assertRaises(ValueError):ledger_download('../config')
