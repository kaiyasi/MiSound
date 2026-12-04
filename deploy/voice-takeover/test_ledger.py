import importlib.util,tempfile,unittest,sqlite3
from pathlib import Path
spec=importlib.util.spec_from_file_location('ledger_store',Path(__file__).parent/'custom_components/mipod_voice/ledger_store.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class LedgerTests(unittest.TestCase):
 def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.store=m.LedgerStore(Path(self.tmp.name)/'ledger.sqlite3')
 def tearDown(self):self.tmp.cleanup()
 def draft(self,request='one',**kwargs):return self.store.execute({'action':'draft','request_id':request,'entry':{'kind':'expense','amount_cents':12000,'note':'午餐','category':'餐飲',**kwargs}},'voice',now=1000)
 def test_draft_confirm_and_idempotency(self):
  d=self.draft();self.assertEqual(self.store.execute({'action':'list'})['expense_cents'],0)
  c={'action':'confirm','draft_id':d['draft_id'],'utterance':'確認記帳'}
  a=self.store.execute(c,'voice',now=1010);b=self.store.execute(c,'voice',now=1011);self.assertEqual(a['entry_id'],b['entry_id']);self.assertEqual(self.store.execute({'action':'list'})['expense_cents'],12000)
 def test_expiry_and_explicit_confirmation(self):
  d=self.draft()
  for time,utterance in [(1001,'對'),(1121,'確認記帳')]:
   with self.assertRaises(ValueError):self.store.execute({'action':'confirm','draft_id':d['draft_id'],'utterance':utterance},'voice',now=time)
  self.assertEqual(self.store.execute({'action':'list'})['entries'],[])
 def test_integer_money_and_negative_guard(self):
  for amount in [0,-1,True,12.34,100_000_001]:
   with self.assertRaises(ValueError):self.draft(str(amount),amount_cents=amount)
 def test_request_mismatch_and_cancel(self):
  d=self.draft()
  with self.assertRaises(ValueError):self.draft(amount_cents=9900)
  self.store.execute({'action':'cancel','draft_id':d['draft_id']},'ha',now=1001)
  with self.assertRaises(ValueError):self.store.execute({'action':'confirm','draft_id':d['draft_id'],'utterance':'確認記帳'},'voice',now=1002)
 def test_amend_void_and_revision_conflict(self):
  d=self.draft();a=self.store.execute({'action':'confirm','draft_id':d['draft_id'],'utterance':'確認記帳'},'voice',now=1010)
  drafts=[self.store.execute({'action':'draft','request_id':str(i),'entry':{'operation':'amend','target_id':'latest','amount_cents':9000}},'voice',now=1020)for i in [1,2]]
  self.store.execute({'action':'confirm','draft_id':drafts[0]['draft_id'],'utterance':'確認記帳'},'voice',now=1021)
  with self.assertRaises(ValueError):self.store.execute({'action':'confirm','draft_id':drafts[1]['draft_id'],'utterance':'確認記帳'},'voice',now=1022)
  self.store.execute({'action':'save','request_id':'void','entry':{'operation':'void','target_id':a['entry_id']}},'ha',now=1030)
  self.assertEqual(self.store.execute({'action':'list'})['expense_cents'],0)
 def test_export_sanitizes_and_backup_restores(self):
  self.store.execute({'action':'save','request_id':'export','entry':{'kind':'income','amount_cents':12345,'note':'=HYPERLINK("test")','category':'其他'}})
  text=self.store.csv_export().decode('utf-8-sig');self.assertIn("'=HYPERLINK",text);self.assertIn('123.45',text)
  backup=Path(self.tmp.name)/'restore.sqlite3';backup.write_bytes(self.store.backup_bytes());restored=m.LedgerStore(backup)
  self.assertEqual(restored.execute({'action':'list'})['income_cents'],12345)
 def test_budget_uses_whole_month_not_filtered_page(self):
  today=m.datetime.now(m.TAIPEI).date();month=today.isoformat()[:7]
  self.store.execute({'action':'set_budget','month':month,'amount_cents':30000})
  for i,category in enumerate(['餐飲','交通','餐飲']):
   self.store.execute({'action':'save','request_id':'budget'+str(i),'entry':{'kind':'expense','amount_cents':10000,'note':'午餐'if category=='餐飲'else'公車','category':category,'payment_method':'現金','memo':'測試備註'}})
  d=self.store.execute({'action':'list','limit':1,'category':'餐飲'})
  self.assertEqual(d['expense_cents'],20000);self.assertEqual(d['budget']['expense_cents'],30000)
  self.assertEqual(d['total_count'],2);self.assertEqual(d['next_offset'],1);self.assertEqual(d['daily'][0]['expense_cents'],20000)
  self.assertEqual(d['categories'][0]['amount_cents'],20000)
  self.assertEqual(m.LedgerStore(self.store.path).execute({'action':'list'})['budget']['amount_cents'],30000)
  self.assertEqual(len(self.store.execute({'action':'list','q':'測試備註','payment_method':'現金'})['entries']),3)
  with self.assertRaises(ValueError):self.store.execute({'action':'set_budget','month':month,'amount_cents':-1})
  with self.assertRaises(ValueError):self.store.execute({'action':'set_budget','month':month,'amount_cents':100},'voice')
 def test_payment_memo_revision_and_audit(self):
  entry={'kind':'expense','amount_cents':5000,'note':'捷運','category':'交通','payment_method':'電子支付','memo':'回家'}
  a=self.store.execute({'action':'save','request_id':'details','entry':entry})['entry']
  self.assertEqual(a['payment_method'],'電子支付');self.assertEqual(a['memo'],'回家')
  self.store.execute({'action':'save','request_id':'edit-details','entry':{'operation':'amend','target_id':a['id'],'target_revision':1,'memo':'去學校'}})
  with self.assertRaises(ValueError):self.store.execute({'action':'save','request_id':'stale','entry':{'operation':'amend','target_id':a['id'],'target_revision':1,'note':'不應覆寫'}})
  events=self.store.execute({'action':'audit','entry_id':a['id']})['audit']
  self.assertEqual(events[0]['before_json']['memo'],'回家');self.assertEqual(events[0]['after_json']['memo'],'去學校')
 def test_legacy_schema_migrates_without_losing_entries(self):
  path=Path(self.tmp.name)/'legacy.sqlite3'
  with sqlite3.connect(path)as db:
   db.execute('CREATE TABLE entries(id TEXT PRIMARY KEY,kind TEXT,amount_cents INTEGER,entry_date TEXT,note TEXT,category TEXT,source TEXT,created_at INTEGER,updated_at INTEGER,revision INTEGER DEFAULT 1,voided INTEGER DEFAULT 0)')
   day=m.datetime.now(m.TAIPEI).date().isoformat();db.execute('INSERT INTO entries(id,kind,amount_cents,entry_date,note,category,source,created_at,updated_at)VALUES(?,?,?,?,?,?,?,?,?)',('old','expense',2000,day,'舊帳目','餐飲','voice',1,1))
  store=m.LedgerStore(path);row=store.execute({'action':'list'})['entries'][0]
  self.assertEqual(row['note'],'舊帳目');self.assertEqual(row['amount_cents'],2000);self.assertEqual(row['payment_method'],'未指定')
 def test_voice_categories_and_no_entries_before_confirmation(self):
  draft=self.store.execute({'action':'draft','request_id':'voice-lunch','entry':{'kind':'expense','amount_cents':12000,'note':'午餐','category':'其他'}},'voice')
  self.assertEqual(draft['entry']['category'],'餐飲');self.assertEqual(self.store.execute({'action':'list'})['entries'],[])
  self.store.execute({'action':'confirm','draft_id':draft['draft_id']},'ha')
  self.assertEqual(self.store.execute({'action':'list','source':'voice'})['total_count'],1)
if __name__=='__main__':unittest.main()
