"""Transactional household ledger. Amounts are integer TWD cents, never floats."""
from contextlib import contextmanager, closing
import csv
import io
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TAIPEI=ZoneInfo('Asia/Taipei')
class LedgerStore:
    def __init__(self,path):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
            CREATE TABLE IF NOT EXISTS entries(
                id TEXT PRIMARY KEY,kind TEXT NOT NULL,amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
                entry_date TEXT NOT NULL,note TEXT NOT NULL,category TEXT NOT NULL,
                source TEXT NOT NULL,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,voided INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS drafts(
                id TEXT PRIMARY KEY,request_id TEXT NOT NULL UNIQUE,body TEXT NOT NULL,
                source TEXT NOT NULL,status TEXT NOT NULL,created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,entry_id TEXT);
            CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY AUTOINCREMENT,entry_id TEXT NOT NULL,
                operation TEXT NOT NULL,at INTEGER NOT NULL,before_json TEXT,after_json TEXT);
            CREATE TABLE IF NOT EXISTS budgets(month TEXT PRIMARY KEY,amount_cents INTEGER NOT NULL,updated_at INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS entries_date ON entries(entry_date,voided);
            ''')
            columns={r['name']for r in db.execute('PRAGMA table_info(entries)')}
            for name,default in [('payment_method','未指定'),('memo','')]:
                if name not in columns:db.execute(f"ALTER TABLE entries ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
        self.path.chmod(0o600)
    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.path,timeout=5)
        db.row_factory=sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()
    def _backup(self,db):
        folder=self.path.parent/'mipod-ledger-backups';folder.mkdir(exist_ok=True)
        target=folder/('ledger-'+datetime.now(TAIPEI).strftime('%Y%m%d')+'.sqlite3')
        if not target.exists():
            # Use a separate read connection: backing up an open write transaction can block.
            with self.connect() as source,closing(sqlite3.connect(target)) as dest:source.backup(dest)
            target.chmod(0o600)
    @staticmethod
    def _validate(body):
        if not isinstance(body,dict):raise ValueError('帳目格式不正確。')
        allowed={'operation','target_id','target_revision','kind','amount_cents','entry_date','note','category','payment_method','memo'}
        if set(body)-allowed:raise ValueError('含有不支援的帳目欄位。')
        operation=body.get('operation','create')
        if operation not in ('create','amend','void'):raise ValueError('不支援此操作。')
        amount=body.get('amount_cents')
        if type(amount) is not int or not 0<amount<=100_000_000:raise ValueError('金額需介於 0.01 與 1,000,000 元。')
        if body.get('kind') not in ('expense','income'):raise ValueError('請指定收入或支出。')
        day=body.get('entry_date')or datetime.now(TAIPEI).date().isoformat()
        try:parsed=datetime.strptime(day,'%Y-%m-%d').date()
        except (TypeError,ValueError):raise ValueError('日期格式不正確。') from None
        if parsed>datetime.now(TAIPEI).date():raise ValueError('目前只記錄已發生的收支，日期不可在未來。')
        note=body.get('note','');category=body.get('category','其他')
        if not isinstance(note,str)or not 1<=len(note.strip())<=120:raise ValueError('請填入 1 至 120 字的用途。')
        if not isinstance(category,str)or not 1<=len(category.strip())<=40:raise ValueError('類別格式不正確。')
        payment=body.get('payment_method','未指定');memo=body.get('memo','')
        if not isinstance(payment,str)or not 1<=len(payment.strip())<=40:raise ValueError('付款方式需為 1 至 40 字。')
        if not isinstance(memo,str)or len(memo)>240:raise ValueError('備註最多 240 字。')
        return {'payment_method':payment.strip(),'memo':memo.strip(),'operation':operation,'kind':body['kind'],'amount_cents':amount,'entry_date':day,'note':note.strip(),'category':category.strip(),**{k:body[k]for k in ('target_id','target_revision')if k in body}}
    @staticmethod
    def _amount(cents):return str(cents//100)+(f'.{cents%100:02d}'if cents%100 else'')
    def _draft(self,db,data,source,now):
        request=data.get('request_id','')
        if not isinstance(request,str)or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}',request):raise ValueError('缺少操作識別碼。')
        previous=db.execute('SELECT * FROM drafts WHERE request_id=?',(request,)).fetchone()
        if previous:
            if previous['source']!=source:raise ValueError('操作來源不一致。')
            stored=json.loads(previous['body'])
            supplied=data.get('entry')or{}
            for key,value in supplied.items():
                if key=='target_id'and value=='latest':continue
                if isinstance(value,str):value=value.strip()
                if key in stored and stored[key]!=value:raise ValueError('同一操作識別碼已用於不同帳目。')
            return self._draft_result(previous)
        body=dict(data.get('entry')or{})
        operation=body.get('operation','create')
        if operation in ('amend','void'):
            target=body.get('target_id')
            old=db.execute('SELECT * FROM entries WHERE voided=0 ORDER BY created_at DESC,rowid DESC LIMIT 1').fetchone()if target=='latest'else db.execute('SELECT * FROM entries WHERE id=? AND voided=0',(target,)).fetchone()
            if not old:raise ValueError('找不到要更正或撤銷的帳目。')
            if 'target_revision'in body and body['target_revision']!=old['revision']:raise ValueError('這筆帳目已在其他地方變更，請重新讀取後再更正。')
            body={**{k:old[k]for k in ('kind','amount_cents','entry_date','note','category','payment_method','memo')},**body,'target_id':old['id'],'target_revision':old['revision']}
        if source=='voice'and body.get('operation','create')=='create'and body.get('category','其他')=='其他':
            note=body.get('note','')
            for category,words in [('餐飲',('早餐','午餐','晚餐','宵夜','咖啡','飲料','便當')),('交通',('捷運','公車','計程車','高鐵','加油','停車')),('薪資',('薪資','薪水')),('居住',('房租','電費','水費'))]:
                if any(w in note for w in words):body['category']=category;break
        body=self._validate(body);identifier=uuid.uuid4().hex
        db.execute('INSERT INTO drafts VALUES(?,?,?,?,?,?,?,?)',(identifier,request,json.dumps(body,ensure_ascii=False),source,'pending',now,now+120,None))
        # Column count is checked by SQLite; use explicit list for future schema changes.
        return self._draft_result(db.execute('SELECT * FROM drafts WHERE id=?',(identifier,)).fetchone())
    def _draft_result(self,row):
        body=json.loads(row['body']);kind='支出'if body['kind']=='expense'else'收入'
        verb={'create':'新增','amend':'更正為','void':'撤銷'}[body['operation']]
        return {'ok':True,'draft_id':row['id'],'status':row['status'],'expires_at':row['expires_at'],'entry':body,'text':f"{verb} {body['entry_date']}，{body['note']}，{kind} {self._amount(body['amount_cents'])} 元。請說確認記帳，或在介面確認。"}
    def _confirm(self,db,data,source,now):
        row=db.execute('SELECT * FROM drafts WHERE id=?',(data.get('draft_id'),)).fetchone()
        if not row:raise ValueError('找不到待確認帳目。')
        if row['source']!=source and source!='ha':raise ValueError('無法確認其他來源的草稿。')
        if row['status']=='confirmed':return {'ok':True,'entry_id':row['entry_id'],'text':'這筆已經記錄，沒有重複新增。'}
        if row['status']!='pending'or now>row['expires_at']:raise ValueError('草稿已取消或超過兩分鐘，請重新記帳。')
        body=json.loads(row['body']);operation=body['operation'];before=None
        if operation=='create':
            identifier=uuid.uuid4().hex
            db.execute('INSERT INTO entries(id,kind,amount_cents,entry_date,note,category,source,created_at,updated_at,payment_method,memo)VALUES(?,?,?,?,?,?,?,?,?,?,?)',(identifier,body['kind'],body['amount_cents'],body['entry_date'],body['note'],body['category'],row['source'],now,now,body.get('payment_method','未指定'),body.get('memo','')))
        else:
            identifier=body['target_id'];old=db.execute('SELECT * FROM entries WHERE id=? AND voided=0',(identifier,)).fetchone()
            if not old or old['revision']!=body['target_revision']:raise ValueError('這筆帳目已變更，請重新確認。')
            before=dict(old)
            db.execute('UPDATE entries SET kind=?,amount_cents=?,entry_date=?,note=?,category=?,updated_at=?,revision=revision+1,voided=?,payment_method=?,memo=? WHERE id=?',(body['kind'],body['amount_cents'],body['entry_date'],body['note'],body['category'],now,int(operation=='void'),body.get('payment_method','未指定'),body.get('memo',''),identifier))
        after=dict(db.execute('SELECT * FROM entries WHERE id=?',(identifier,)).fetchone())
        db.execute('INSERT INTO audit(entry_id,operation,at,before_json,after_json)VALUES(?,?,?,?,?)',(identifier,operation,now,json.dumps(before,ensure_ascii=False)if before else None,json.dumps(after,ensure_ascii=False)))
        db.execute("UPDATE drafts SET status='confirmed',entry_id=? WHERE id=?",(identifier,row['id']))
        return {'ok':True,'entry_id':identifier,'entry':after,'text':'已撤銷這筆帳目。'if operation=='void'else'已記下，'+body['note']+'，'+('支出'if body['kind']=='expense'else'收入')+' '+self._amount(body['amount_cents'])+' 元。'}
    def execute(self,data,source='ha',now=None):
        now=int(time.time())if now is None else now
        if not isinstance(data,dict):raise ValueError('請求格式不正確。')
        action=data.get('action','list')
        with self.connect() as db:
            if action in ('draft','confirm','save','cancel','set_budget'):
                self._backup(db)
                db.execute('BEGIN IMMEDIATE')
            if action in ('draft','save'):
                result=self._draft(db,data,source,now)
                if action=='save':
                    if source!='ha':raise ValueError('語音帳目必須先確認。')
                    result=self._confirm(db,{'draft_id':result['draft_id']},source,now)
            elif action=='confirm':
                if source=='voice'and data.get('utterance')!='確認記帳':raise ValueError('請明確說確認記帳。')
                result=self._confirm(db,data,source,now)
            elif action=='cancel':
                db.execute("UPDATE drafts SET status='cancelled' WHERE id=? AND status='pending' AND (?='ha' OR source=?)",(data.get('draft_id'),source,source));result={'ok':True,'text':'已取消，沒有寫入帳目。'}
            elif action in ('list','summary'):result=self._list(db,data,now)
            elif action=='set_budget':
                if source!='ha':raise ValueError('請在記帳介面設定預算。')
                month=data.get('month','');amount=data.get('amount_cents')
                self._month(month)
                if type(amount)is not int or not 0<=amount<=100_000_000:raise ValueError('預算需為 0 至 1,000,000 元；0 表示不設定。')
                db.execute('INSERT INTO budgets VALUES(?,?,?) ON CONFLICT(month) DO UPDATE SET amount_cents=excluded.amount_cents,updated_at=excluded.updated_at',(month,amount,now))
                result={'ok':True,'text':'預算已更新。'}
            elif action=='audit':
                if source!='ha':raise ValueError('請在記帳介面查看異動紀錄。')
                rows=[dict(r)for r in db.execute('SELECT * FROM audit WHERE entry_id=? ORDER BY id DESC LIMIT 100',(data.get('entry_id'),))]
                for row in rows:
                    for key in ('before_json','after_json'):row[key]=json.loads(row[key])if row[key]else None
                result={'ok':True,'audit':rows}
            else:raise ValueError('不支援此帳本操作。')
            return result
    @staticmethod
    def _month(month):
        if not isinstance(month,str)or not re.fullmatch(r'\d{4}-\d{2}',month):raise ValueError('月份格式需為 YYYY-MM。')
        first=datetime.strptime(month+'-01','%Y-%m-%d').date()
        return first,(first.replace(day=28)+timedelta(days=4)).replace(day=1)
    def _list(self,db,data,now):
        today=datetime.now(TAIPEI).date();start=data.get('start')or today.replace(day=1).isoformat();end=data.get('end')or today.isoformat()
        for day in (start,end):
            if not isinstance(day,str)or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',day):raise ValueError('日期格式需為 YYYY-MM-DD。')
            datetime.strptime(day,'%Y-%m-%d')
        if start>end:raise ValueError('開始日期不可晚於結束日期。')
        clauses=['voided=0','entry_date BETWEEN ? AND ?'];args=[start,end]
        for key in ('kind','category','source','payment_method'):
            value=data.get(key,'')
            if not isinstance(value,str)or len(value)>40:raise ValueError('篩選條件格式不正確。')
            if value:clauses.append(key+'=?');args.append(value)
        query=data.get('q','')
        if not isinstance(query,str)or len(query)>120:raise ValueError('搜尋內容最多 120 字。')
        if query:
            clauses.append('(instr(lower(note),lower(?))>0 OR instr(lower(memo),lower(?))>0)');args.extend([query,query])
        try:offset=int(data.get('offset',0));limit=int(data.get('limit',100))
        except (TypeError,ValueError):raise ValueError('頁碼格式不正確。')from None
        if not 0<=offset<=1_000_000 or not 1<=limit<=200:raise ValueError('頁碼超過範圍。')
        where=' AND '.join(clauses)
        count=db.execute('SELECT COUNT(*) FROM entries WHERE '+where,args).fetchone()[0]
        rows=[dict(r)for r in db.execute('SELECT * FROM entries WHERE '+where+' ORDER BY entry_date DESC,created_at DESC,rowid DESC LIMIT ? OFFSET ?',args+[limit,offset])]
        totals={r['kind']:r['total']for r in db.execute('SELECT kind,SUM(amount_cents)AS total FROM entries WHERE '+where+' GROUP BY kind',args)}
        categories=[dict(r)for r in db.execute("SELECT category,SUM(amount_cents)AS amount_cents,COUNT(*)AS count FROM entries WHERE "+where+" AND kind='expense' GROUP BY category ORDER BY amount_cents DESC",args)]
        days={}
        for row in db.execute('SELECT entry_date,kind,SUM(amount_cents)AS amount_cents FROM entries WHERE '+where+' GROUP BY entry_date,kind ORDER BY entry_date',args):
            day=days.setdefault(row['entry_date'],{'date':row['entry_date'],'expense_cents':0,'income_cents':0});day[row['kind']+'_cents']=row['amount_cents']
        month=data.get('month')or start[:7];first,next_month=self._month(month)
        budget=db.execute('SELECT amount_cents FROM budgets WHERE month=?',(month,)).fetchone()
        month_expense=db.execute("SELECT COALESCE(SUM(amount_cents),0) FROM entries WHERE voided=0 AND kind='expense' AND entry_date>=? AND entry_date<?",(first.isoformat(),next_month.isoformat())).fetchone()[0]
        pending=[self._draft_result(r)for r in db.execute("SELECT * FROM drafts WHERE status='pending' AND expires_at>=? ORDER BY created_at DESC LIMIT 20",(now,))]
        choices={key:[r[0]for r in db.execute('SELECT DISTINCT '+key+' FROM entries WHERE voided=0 ORDER BY '+key)]for key in ('category','payment_method')}
        return {'ok':True,'currency':'TWD','start':start,'end':end,'entries':rows,'pending':pending,'total_count':count,'offset':offset,'next_offset':offset+len(rows)if offset+len(rows)<count else None,'categories':categories,'daily':list(days.values()),'choices':choices,'budget':{'month':month,'amount_cents':budget[0]if budget else 0,'expense_cents':month_expense},'expense_cents':totals.get('expense',0),'income_cents':totals.get('income',0),'text':f"{start} 至 {end}，支出 {self._amount(totals.get('expense',0))} 元，收入 {self._amount(totals.get('income',0))} 元。"}

    def backup_bytes(self):
        with self.connect()as source,closing(sqlite3.connect(':memory:'))as dest:
            source.backup(dest)
            return dest.serialize()
    def csv_export(self):
        out=io.StringIO();writer=csv.writer(out);writer.writerow(['日期','收支','金額（新臺幣）','類別','用途','編號','付款方式','備註'])
        with self.connect()as db:
            for row in db.execute('SELECT * FROM entries WHERE voided=0 ORDER BY entry_date,created_at'):
                def safe(value):return "'"+value if value.lstrip().startswith(('=','+','-','@'))else value
                writer.writerow([row['entry_date'],'支出'if row['kind']=='expense'else'收入',self._amount(row['amount_cents']),safe(row['category']),safe(row['note']),row['id'],safe(row['payment_method']),safe(row['memo'])])
        return ('\ufeff'+out.getvalue()).encode('utf-8')
