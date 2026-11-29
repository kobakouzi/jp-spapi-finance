"""Archive Seller Central date-range CSVs offline; never book or add them to Finances."""
import csv
import io
import json
from datetime import datetime,timezone
from pathlib import Path
from .core import digest,encode,now,date,decode_document
from .settlements import sha,private_write

LEGACY_KIND='SELLER_CENTRAL_DATE_RANGE_LEGACY_SETTLED'
KIND='SELLER_CENTRAL_DATE_RANGE_POSTED_INCLUDING_DEFERRED'
SCHEMA='''CREATE TABLE IF NOT EXISTS amazon_finance_external_statements (
 document_key TEXT PRIMARY KEY, source_kind TEXT NOT NULL, period_start TEXT NOT NULL,
 period_end TEXT NOT NULL, observed_at TEXT NOT NULL, source_name TEXT NOT NULL,
 original_sha256 TEXT NOT NULL, original_bytes BLOB NOT NULL, row_count INTEGER NOT NULL,
 columns_json TEXT NOT NULL, preamble_json TEXT NOT NULL, rows_json TEXT NOT NULL,
 UNIQUE(source_kind,period_start,period_end,original_sha256));'''
REQUIRED={'日付/時間','決済番号','トランザクションの種類','注文番号','SKU','合計'}

def parse_csv(content):
    text=decode_document(content)
    raw=list(csv.reader(io.StringIO(text)))
    header_index=next((i for i,r in enumerate(raw) if REQUIRED.issubset(set(r))),None)
    if header_index is None:raise ValueError('Unknown date-range statement schema')
    columns=raw[header_index]
    if len(columns)!=len(set(columns)):raise ValueError('Duplicate statement columns')
    rows=[]
    for n,r in enumerate(raw[header_index+1:],header_index+2):
        if not r:continue
        if len(r)!=len(columns):raise ValueError('Statement row width mismatch')
        fields=dict(zip(columns,r))
        rows.append({'source_row_number':n,'raw_fields':fields,'source_text_issues':[k for k,v in fields.items() if '\ufffd' in v]})
    return columns,raw[:header_index],rows

def record(db,path,start,end,*,apply=False):
    start,end=date(start).isoformat(),date(end).isoformat()
    if date(start)>=date(end):raise ValueError('Invalid statement period')
    content=Path(path).read_bytes();columns,preamble,rows=parse_csv(content)
    kind=KIND if 'トランザクションのステータス' in columns else LEGACY_KIND
    if kind==LEGACY_KIND and date(end).year>2025:raise ValueError('Missing transaction status in modern statement')
    h=sha(content);key=digest([kind,start,end,h])
    exists=db.execute("select 1 from sqlite_master where name='amazon_finance_external_statements'").fetchone()
    reused=bool(exists and db.execute('select 1 from amazon_finance_external_statements where document_key=?',(key,)).fetchone())
    if apply:
        if db.in_transaction:raise RuntimeError('Clean DB connection required')
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(SCHEMA)
            db.execute('INSERT OR IGNORE INTO amazon_finance_external_statements VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
              (key,kind,start,end,now(),Path(path).name,h,content,len(rows),encode(columns),encode(preamble),encode(rows)))
    return {'document_key':key,'row_count':len(rows),'reused':reused,'mode':'APPLIED' if apply else 'DRY_RUN','network_calls':0}

def append_package(db,destination,account_ref):
    dest=Path(destination);mp=dest/'manifest.json';manifest=json.loads(mp.read_text())
    if manifest.get('supplementary_documents'):raise ValueError('Supplementary documents already published')
    docs=[]
    for r in db.execute('SELECT * FROM amazon_finance_external_statements ORDER BY period_start,observed_at'):
        d=dict(r);rows=json.loads(d['rows_json']);seen={};out=[]
        for row in rows:
            h=digest(row['raw_fields']);seen[h]=seen.get(h,0)+1
            out.append({**row,'row_hash':h,'identical_row_ordinal':seen[h],
             'evidence_key':digest([d['source_kind'],account_ref,d['period_start'],d['period_end'],h,seen[h]]),
             'booking_status':'EVIDENCE_ONLY_NOT_POSTED','transaction_status':row['raw_fields'].get('トランザクションのステータス')})
        b=b''.join((encode(x)+'\n').encode() for x in out)
        raw_name=f"supplementary/{d['document_key']}.csv.original";rows_name=f"supplementary/{d['document_key']}.jsonl"
        private_write(dest/raw_name,d['original_bytes']);private_write(dest/rows_name,b)
        docs.append({k:d[k] for k in ['document_key','source_kind','period_start','period_end','observed_at','original_sha256','row_count']})
        docs[-1].update(original_file=raw_name,rows_file=rows_name,rows_sha256=sha(b),columns=json.loads(d['columns_json']),
           purpose='CORROBORATION_NOT_ADDITIVE',includes_deferred=d['source_kind']==KIND)
    manifest['supplementary_documents']=docs
    manifest['coverage']['date_range_exports']=[{'start':d['period_start'],'end':d['period_end'],'rows':d['row_count']} for d in docs]
    # Only called before publication/consumer receipt; rebuild staged manifest atomically.
    tmp=mp.with_suffix('.json.tmp');private_write(tmp,(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n').encode());tmp.replace(mp)
    return manifest
