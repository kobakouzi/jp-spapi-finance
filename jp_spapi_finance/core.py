"""Offline plans, additive evidence storage and conservative reconciliation."""
import csv
import io
import json
import hashlib
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

MARKETPLACE = 'A1VC38T7YXB528'
from .config import load_target
TARGET = load_target()
REPORTS = {
 'orders': 'GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL',
 'returns': 'GET_FBA_FULFILLMENT_CUSTOMER_RETURNS_DATA',
 'reimbursements': 'GET_FBA_REIMBURSEMENTS_DATA',
 'removals': 'GET_FBA_FULFILLMENT_REMOVAL_ORDER_DETAIL_DATA',
 'removal_shipments': 'GET_FBA_FULFILLMENT_REMOVAL_SHIPMENT_DETAIL_DATA',
 'ledger': 'GET_LEDGER_DETAIL_VIEW_DATA',
}
SETTLEMENT_REPORT = 'GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2'
READ_REPORT_TYPES = set(REPORTS.values()) | {SETTLEMENT_REPORT}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS amazon_finance_requests (
 request_key TEXT PRIMARY KEY, operation TEXT NOT NULL, specification TEXT NOT NULL,
 status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
 http_status INTEGER, request_id TEXT, response_json TEXT, error_code TEXT);
CREATE TABLE IF NOT EXISTS amazon_finance_transaction_observations (
 observation_id INTEGER PRIMARY KEY, account_key TEXT NOT NULL, transaction_id TEXT NOT NULL,
 content_hash TEXT NOT NULL, observed_at TEXT NOT NULL, request_key TEXT NOT NULL,
 payload TEXT NOT NULL, UNIQUE(account_key,transaction_id,content_hash));
CREATE TABLE IF NOT EXISTS amazon_finance_report_rows (
 evidence_id TEXT PRIMARY KEY, report_id TEXT NOT NULL, report_type TEXT NOT NULL,
 document_id TEXT NOT NULL, row_number INTEGER NOT NULL, content_hash TEXT NOT NULL,
 observed_at TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL,
 payload TEXT NOT NULL, UNIQUE(report_id,row_number,content_hash));
CREATE TABLE IF NOT EXISTS amazon_finance_imports (
 report_id TEXT NOT NULL, content_hash TEXT NOT NULL, observed_at TEXT NOT NULL,
 row_count INTEGER NOT NULL, PRIMARY KEY(report_id,content_hash));
'''

def now(): return datetime.now(timezone.utc).isoformat()
def encode(x): return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
def digest(x): return hashlib.sha256(encode(x).encode()).hexdigest()
def date(value):
    d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if d.utcoffset() is None: raise ValueError('Timezone required')
    return d.astimezone(timezone.utc)
def window(start, end):
    a,b = date(start),date(end)
    if not a < b or b-a > timedelta(days=180): raise ValueError('Period must be positive and <=180 days')
    return a.isoformat(),b.isoformat()
def finances_plan(start=None, end=None, *, order_id=None):
    params = {'marketplaceId': MARKETPLACE}
    if order_id:
        if not re.fullmatch(r'(?:\d{3}|S\d{2})-\d{7}-\d{7}', order_id): raise ValueError('Invalid order ID')
        params.update(relatedIdentifierName='ORDER_ID',relatedIdentifierValue=order_id)
    else:
        a,b = window(start,end)
        params.update(postedAfter=a,postedBefore=b)
    return {'operation':'amazon_finances', 'method':'GET',
            'path':'/finances/2024-06-19/transactions', 'params':params}
def report_plan(kind,start,end,target=TARGET, *, account_wide=False):
    a,b = window(start,end)
    if kind not in REPORTS: raise ValueError('Unsupported report type')
    if kind=='orders' and date(b)-date(a)>timedelta(days=30): raise ValueError('Use <=30-day order report windows')
    body={'reportType':REPORTS[kind], 'dataStartTime':a,'dataEndTime':b,'marketplaceIds':[MARKETPLACE]}
    if kind=='ledger' and not account_wide: body['reportOptions']={'ASIN':target['asin']}
    return {'operation':'amazon_reports_create','method':'POST','path':'/reports/2021-06-30/reports','body':body}
def initialize(path):
    db=sqlite3.connect(path,timeout=5)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(SCHEMA)
    return db

def store_transactions(db, payload, request_key, account_key, observed_at=None):
    added=0
    for tx in (payload.get('transactions') or []):
        tid=tx.get('transactionId')
        if not tid: raise ValueError('Transaction without stable ID; checkpoint requires review')
        metadata=tx.get('sellingPartnerMetadata') or {}
        seller=metadata.get('sellingPartnerId')
        canonical_account=digest([seller,metadata.get('marketplaceId') or MARKETPLACE])[:24] if seller else account_key
        cur=db.execute('''INSERT OR IGNORE INTO amazon_finance_transaction_observations
         (account_key,transaction_id,content_hash,observed_at,request_key,payload) VALUES(?,?,?,?,?,?)''',
         (canonical_account,tid,digest(tx),observed_at or now(),request_key,encode(tx)))
        added+=cur.rowcount
    return added

def decode_document(content):
    for codec in ('utf-8-sig','cp932','utf-16'):
        try: return content.decode(codec)
        except UnicodeError: continue
    raise ValueError('Unknown report encoding')

def import_report(db, content, *, report_id, document_id, report_type, start, end):
    if report_type not in READ_REPORT_TYPES: raise ValueError('Report type not allowed')
    start,end=date(start).isoformat(),date(end).isoformat()
    if date(end)<=date(start):raise ValueError('Invalid report period')
    h=hashlib.sha256(content).hexdigest()
    if db.execute('SELECT 1 FROM amazon_finance_imports WHERE report_id=? AND content_hash=?',(report_id,h)).fetchone():
        return {'reused':True,'rows':0}
    text=decode_document(content)
    header=text.splitlines()[0] if text.splitlines() else ''
    delimiter='\t' if '\t' in header else ','
    parsed=list(csv.DictReader(io.StringIO(text), delimiter=delimiter))
    aliases={'ASIN':'asin','SKU':'sku','MSKU':'msku','FNSKU':'fnsku'}
    # Japan-generated documents may use localized CSV rather than the documented TSV.
    if report_type==REPORTS['reimbursements']:
        aliases.update({'承認日':'approval-date','返金 ID':'reimbursement-id','ケース ID':'case-id',
          'Amazon注文番号':'amazon-order-id','理由':'reason','商品名':'product-name',
          'コンディション':'condition','通貨単位':'currency-unit','商品あたりの返金額':'amount-per-unit',
          '合計返金額':'amount-total','数量':'quantity-reimbursed-cash'})
    if report_type==REPORTS['removals']:
        aliases.update({'依頼日':'request-date','依頼番号':'order-id','注文元':'order-source',
          '依頼のタイプ':'order-type','依頼のステータス':'order-status','更新日':'last-updated-date',
          '出品者SKU':'sku','商品のステータス':'disposition','依頼した数':'requested-quantity',
          'キャンセルした数':'cancelled-quantity','廃棄した数':'disposed-quantity','発送した数':'shipped-quantity',
          '処理中の数':'in-process-quantity','返送/廃棄手数料':'removal-fee','通貨':'currency'})
    if report_type==REPORTS['returns']:
        aliases.update({'返品日':'return-date','注文番号':'order-id','出品者SKU':'sku','商品名':'product-name',
          '数量':'quantity','FC':'fulfillment-center-id','商品の状態':'detailed-disposition',
          '理由':'reason','lpn':'license-plate-number','お客様のコメント':'customer-comments'})
    rows=[]
    for original in parsed:
        if None in original:raise ValueError('Unexpected extra report columns')
        row={aliases.get(k,k):v for k,v in original.items()}
        if len(row)!=len(original):raise ValueError('Conflicting localized headers')
        row['_original_report_row']=original
        rows.append(row)
    if rows and (None in rows[0] or not any(k.lower() in ('asin','sku','msku','fnsku') for k in rows[0])):
        raise ValueError('Unexpected report schema; no inference permitted')
    at=now()
    with db:
        for i,row in enumerate(rows,2):
            key=digest([report_id,i,digest(row)])
            db.execute('INSERT OR IGNORE INTO amazon_finance_report_rows VALUES(?,?,?,?,?,?,?,?,?,?)',
                (key,report_id,report_type,document_id,i,digest(row),at,start,end,encode(row)))
        db.execute('INSERT INTO amazon_finance_imports VALUES(?,?,?,?)',(report_id,h,at,len(rows)))
    return {'reused':False,'rows':len(rows)}

def identifiers(obj):
    out={}
    for x in (obj.get('relatedIdentifiers') or []):
        k=x.get('relatedIdentifierName',x.get('itemRelatedIdentifierName'))
        v=x.get('relatedIdentifierValue',x.get('itemRelatedIdentifierValue'))
        if k and v: out[k]=v
    return out

def matches(obj,target):
    """Explicit conflicting ASIN/SKU blocks association, even when another key matches."""
    norm={str(k).lower():v for k,v in obj.items()}
    if norm.get('asin') and norm['asin']!=target['asin']: return []
    if norm.get('sku',norm.get('msku')) and norm.get('sku',norm.get('msku')) not in target['skus']: return []
    if norm.get('fnsku') and norm['fnsku'] not in target['fnskus']: return []
    return [k for k,valid in [('asin',[target['asin']]),('sku',target['skus']),('msku',target['skus']),('fnsku',target['fnskus'])] if norm.get(k) in valid]

def context_match(obj,target):
    contexts=[c for c in (obj.get('contexts') or []) if c.get('contextType')=='ProductContext']
    evidence=[]
    for c in contexts:
        if (c.get('asin') or c.get('sku')) and not matches(c,target): return []
        evidence+=matches(c,target)
    return sorted(set(evidence))

def leaves(nodes,path=()):
    for i,node in enumerate(nodes):
        p=path+(f'{i}:{node.get("breakdownType", "UNKNOWN")}',)
        children=node.get('breakdowns') or []
        if children: yield from leaves(children,p)
        else: yield p,node.get('breakdownType'),node.get('breakdownAmount') or {}

CATEGORY={'OurPricePrincipal':'product_sales','OurPriceTax':'product_sales','Principal':'product_sales','Commission':'selling_fees','ReferralFee':'selling_fees',
 'FBAPerUnitFulfillmentFee':'fba_fulfillment_fees','FBAPerOrderFulfillmentFee':'fba_fulfillment_fees',
 'FBAWeightBasedFee':'fba_fulfillment_fees','RefundCommission':'selling_fee_refunds',
 'FBAInboundTransportationFee':'inbound_fees','FBAInboundTransportationProgramFee':'inbound_fees',
 'FBAInboundPlacementServiceFee':'inbound_fees','FBARemovalFee':'removal_disposal_fees',
 'FBADisposalFee':'removal_disposal_fees','FBAInventoryReimbursement':'reimbursements'}

def economic_transactions(rows):
    """Collapse explicit deferred/release identity links, never use matching amounts alone."""
    bykey={}
    for r in rows:
        metadata=(json.loads(r['payload']).get('sellingPartnerMetadata') or {})
        seller=metadata.get('sellingPartnerId')
        account=digest([seller,metadata.get('marketplaceId') or MARKETPLACE])[:24] if seller else r['account_key']
        key=(account,r['transaction_id'])
        if key not in bykey or r['observation_id']>bykey[key]['observation_id']:bykey[key]=r
    parent={k:k for k in bykey}
    def find(k):
        while parent[k]!=k:
            parent[k]=parent[parent[k]];k=parent[k]
        return k
    for key,row in bykey.items():
        tx=json.loads(row['payload']);ids=identifiers(tx)
        for field in ('DEFERRED_TRANSACTION_ID','RELEASE_TRANSACTION_ID'):
            other=(key[0],ids.get(field))
            if other in bykey:parent[find(key)]=find(other)
    groups={}
    for key,row in bykey.items():groups.setdefault(find(key),[]).append(row)
    selected=[];excluded=[];conflicts=[]
    def signature(tx):
        def unit(i):
            ctx=[{k:c.get(k) for k in ('asin','sku','quantityShipped','fulfillmentNetwork')} for c in (i.get('contexts') or []) if c.get('contextType')=='ProductContext']
            return {'contexts':ctx,'total':i.get('totalAmount'),
                    'leaves':[(list(p),k,v) for p,k,v in leaves(i.get('breakdowns') or [])]}
        return digest({'type':tx.get('transactionType'),'total':tx.get('totalAmount'),
            'items':[unit(i) for i in tx.get('items') or []],
            'breakdowns':[(list(p),k,v) for p,k,v in leaves(tx.get('breakdowns') or [])]})
    for group in groups.values():
        if len(group)==1:selected+=group;continue
        txs=[json.loads(r['payload']) for r in group]
        if len({signature(t) for t in txs})!=1:
            conflicts.append({'transaction_ids':[t['transactionId'] for t in txs], 'reason':'LINKED_TRANSACTION_MONEY_CONFLICT'});continue
        eligible=[r for r in group if json.loads(r['payload']).get('transactionStatus')=='RELEASED']
        if not eligible:eligible=[r for r in group if json.loads(r['payload']).get('transactionStatus')=='DEFERRED_RELEASED']
        if not eligible:eligible=group
        chosen=max(eligible,key=lambda r:(json.loads(r['payload']).get('postedDate') or '',r['transaction_id']))
        selected.append(chosen)
        excluded.append({'counted_transaction_id':chosen['transaction_id'],
          'excluded_transaction_ids':[r['transaction_id'] for r in group if r['transaction_id']!=chosen['transaction_id']],
          'basis':'EXPLICIT_DEFERRED_RELEASE_LINK_AND_IDENTICAL_MONETARY_BREAKDOWN'})
    return selected,excluded,conflicts

def reconcile(db,target=TARGET):
    """Never blend report totals with Finances entries. Unknown is null, not zero."""
    totals={k:None for k in ['product_sales','buyer_refunds','selling_fees','selling_fee_refunds',
        'fba_fulfillment_fees','inbound_fees','removal_disposal_fees','reimbursements','other']}
    evidence=[]; held=[]
    # A removal ORDER_ID can be joined only using a complete, account-wide report
    # whose entire order contains this target, and an exact billed-total match.
    removal_groups={}
    for record in db.execute('SELECT * FROM amazon_finance_report_rows WHERE report_type=?',(REPORTS['removals'],)):
        d=json.loads(record['payload']);key=(record['report_id'],d.get('order-id'))
        if key[1]:removal_groups.setdefault(key,[]).append((record,d))
    removal_links={}
    for (rid,oid),group in removal_groups.items():
        if not all(matches(d,target) and d.get('order-status') in ('完了','Completed') and d.get('currency')=='JPY' and d.get('removal-fee') not in (None,'') for _,d in group):continue
        amount=sum((Decimal(d['removal-fee']) for _,d in group),Decimal('0'))
        candidate={'report_id':rid,'amount':amount,'evidence_ids':[r['evidence_id'] for r,_ in group],
                   'observed_at':max(r['observed_at'] for r,_ in group)}
        if oid not in removal_links or candidate['observed_at']>removal_links[oid]['observed_at']:removal_links[oid]=candidate
    txs=db.execute('''SELECT t.* FROM amazon_finance_transaction_observations t JOIN
     (SELECT account_key,transaction_id,MAX(observation_id) n FROM amazon_finance_transaction_observations
      GROUP BY account_key,transaction_id) x ON x.n=t.observation_id''').fetchall()
    txs,linked_duplicates,link_conflicts=economic_transactions(txs)
    held.extend(link_conflicts)
    for row in txs:
        tx=json.loads(row['payload']); typ=tx.get('transactionType','')
        if tx.get('transactionStatus') not in ('RELEASED','DEFERRED_RELEASED'):
            held.append({'transaction_id':tx.get('transactionId'),'reason':'UNRELEASED_OR_UNKNOWN_STATUS'});continue
        items=tx.get('items') or []
        units=items if items else [tx]
        removal_link=removal_links.get(identifiers(tx).get('ORDER_ID'))
        removal_basis=None
        money=tx.get('totalAmount') or {}
        if removal_link and tx.get('description')=='FBARemoval' and money.get('currencyCode')=='JPY' and money.get('currencyAmount') is not None:
            if Decimal(str(money['currencyAmount']))==-removal_link['amount']:
                removal_basis=['REMOVAL_ORDER_ID_REPORT_ALL_ITEMS_TARGET_AND_EXACT_TOTAL']
        for index,item in enumerate(units):
            basis=context_match(item,target)
            if not basis and removal_basis and not any(c.get('asin') or c.get('sku') for c in item.get('contexts') or []):basis=removal_basis
            if not basis:
                if not items or context_match(tx,target) or not any(c.get('asin') or c.get('sku') for c in item.get('contexts') or []):
                    held.append({'transaction_id':tx.get('transactionId'),'reason':'NO_EXACT_ITEM_MATCH_OR_SHARED_CHARGE','identifiers':identifiers(tx)})
                continue
            parts=list(leaves(item.get('breakdowns') or []))
            if not parts:
                held.append({'transaction_id':tx['transactionId'],'reason':'MISSING_BREAKDOWN'});continue
            for path,kind,money in parts:
                if money.get('currencyCode')!='JPY' or money.get('currencyAmount') is None:
                    held.append({'transaction_id':tx['transactionId'],'reason':'MISSING_AMOUNT_OR_NON_JPY'});continue
                amount=Decimal(str(money['currencyAmount']))
                if not amount.is_finite(): raise ValueError('Non-finite currency amount')
                ancestor_types=[part.split(':',1)[1] for part in path]
                category=next((CATEGORY[k] for k in reversed(ancestor_types) if k in CATEGORY),'other')
                if category=='selling_fees' and typ=='Refund':category='selling_fee_refunds'
                if category=='product_sales' and typ=='Refund':category='buyer_refunds'
                elif category=='product_sales' and typ!='Shipment':category='other'
                # Only explicit reimbursement type. No inference from Japanese free text.
                if typ=='FBAInventoryReimbursement' and kind in ('Principal','FBAInventoryReimbursement'):
                    category='reimbursements'
                old=Decimal(totals[category] or '0');totals[category]=str(old+amount)
                evidence.append({'transaction_id':tx['transactionId'],'transaction_type':typ,
                  'status':tx.get('transactionStatus'),'posted_at':tx.get('postedDate'),
                  'observed_at':row['observed_at'],'request_key':row['request_key'],
                  'identifiers':identifiers(tx),'item_identifiers':identifiers(item),
                  'item_index':index,'match_basis':basis,'breakdown_path':list(path),
                  'category':category,'amount':str(amount),'currency':'JPY','source_breakdown_type':kind,
                  'report_evidence_ids':removal_link['evidence_ids'] if removal_basis else []})
    reports=[]
    for row in db.execute('SELECT * FROM amazon_finance_report_rows ORDER BY observed_at,report_id,row_number'):
        obj=json.loads(row['payload']);basis=matches(obj,target)
        if basis: reports.append({**dict(row),'payload':obj,'match_basis':basis})
    return {'target':target,'finances_totals_jpy':totals,'financial_evidence':evidence,
      'report_evidence':reports,'held':held,'linked_duplicates_excluded':linked_duplicates,'coverage':'PARTIAL_UNLESS_ALL_CHECKPOINTS_COMPLETE',
      'notes':['Report evidence is corroboration, never added to Finances totals.',
       'Returns are inventory movements, not proof of buyer refunds.',
       'Shared inbound charges are unallocated; direct carrier payments are outside Amazon.',
       'Estimates, purchase costs, points and existing profit rules are unchanged.']}
