"""Immutable offline settlement evidence export for a downstream ledger. No API calls."""
import collections
import gzip
import hashlib
import json
import os
import re
import shutil
from decimal import Decimal, InvalidOperation
from pathlib import Path
from .core import SETTLEMENT_REPORT, digest, encode, now
from . import config as settings

VERSION='amazon_settlement_evidence.v1'

def sha(data):return hashlib.sha256(data).hexdigest()
def private_write(path,data):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as f:f.write(data)

def row_amount(value,currency):
    if value in ('',None):return None,'NO_AMOUNT'
    if currency!='JPY':return None,'NON_JPY_OR_UNKNOWN_CURRENCY'
    text=str(value)
    if re.fullmatch(r'-?\d{1,3}(,\d{3})+(\.\d+)?',text):text=text.replace(',','')
    if not re.fullmatch(r'-?\d+(\.\d+)?',text):return None,'AMOUNT_REQUIRES_REVIEW'
    n=Decimal(text)
    return format(n,'f'),'OBSERVED_ACTUAL_EVIDENCE'

def export_package(db,project_root,destination,*,listing,account_ref,extra_reports=()):
    """Export all listed imported reports, refuse to label a partial download complete."""
    destination=Path(destination);project_root=Path(project_root)
    if destination.exists():raise FileExistsError('Use a new immutable export directory')
    if not listing.get('listing_complete'):raise ValueError('Listing incomplete')
    metadata={r['reportId']:r for r in listing['reports']}
    for r in extra_reports:metadata[r['reportId']]=r
    manifest={'schema_version':VERSION,'producer':'jp-spapi-finance','consumer':'downstream-ledger',
      'created_at':now(),'account_ref':account_ref,'marketplace_id':'A1VC38T7YXB528',
      'purpose':'EVIDENCE_ONLY_NOT_POSTED','documents':[],
      'coverage':{'listing_observed_at':listing['observed_at'],'listing_complete':True,
        'api_report_count':len(listing['reports']),'api_retention_days':90,
        'older_history_complete':False,'open_current_settlement_included':False,
        'note':'Finances and settlement report amounts must not be added together.'}}
    prepared=[]
    for rid,meta in sorted(metadata.items(),key=lambda x:x[1]['dataStartTime']):
        if meta.get('reportType')!=SETTLEMENT_REPORT:raise ValueError('Settlement evidence only')
        imports=db.execute('SELECT * FROM amazon_finance_imports WHERE report_id=?',(rid,)).fetchall()
        if len(imports)!=1:raise ValueError('Missing or revised report needs review: '+rid)
        records=db.execute('SELECT * FROM amazon_finance_report_rows WHERE report_id=? ORDER BY row_number',(rid,)).fetchall()
        original=[json.loads(r['payload']) for r in records]
        originals=[d.get('_original_report_row',d) for d in original]
        sids={d.get('settlement-id') for d in originals if d.get('settlement-id')}
        if len(sids)!=1:raise ValueError('Exactly one settlement ID required per report')
        sid=next(iter(sids));currencies={d.get('currency') for d in originals if d.get('currency')}
        header_currency=next(iter(currencies)) if len(currencies)==1 else None
        docpath=settings.data_dir(project_root)/'finance_documents'/(digest(meta['reportDocumentId'])+'.bin')
        if not docpath.is_file():raise ValueError('Missing original downloaded document')
        raw=docpath.read_bytes();raw_hash=sha(raw)
        checkpoint_path=docpath.with_suffix('.json')
        checkpoint=json.loads(checkpoint_path.read_text())
        if checkpoint.get('status')!='DOWNLOADED':raise ValueError('Download not complete')
        doc_id=digest([account_ref,rid,raw_hash])
        seen=collections.Counter();lines=[]
        for record,d in zip(records,originals):
            h=digest(d);seen[h]+=1
            evidence_key=digest([VERSION,account_ref,sid,h,seen[h]])
            currency=d.get('currency') or header_currency
            amount,status=row_amount(d.get('amount'),currency)
            lines.append({'evidence_key':evidence_key,'row_hash':h,'identical_row_ordinal':seen[h],
              'settlement_id':sid,'source_row_number':record['row_number'],
              'amount':amount,'currency':currency,'currency_basis':'ROW' if d.get('currency') else 'SETTLEMENT_HEADER' if header_currency else 'UNKNOWN',
              'amount_status':status,'raw_fields':d,'booking_status':'EVIDENCE_ONLY_NOT_POSTED'})
        serialized=b''.join((encode(x)+'\n').encode() for x in lines)
        doc={'document_key':doc_id,'report_id':rid,'report_document_id':meta['reportDocumentId'],
             'source':meta.get('source','SP_API_REPORTS'),'settlement_id':sid,
             'period_start':meta['dataStartTime'],'period_end':meta['dataEndTime'],
             'observed_at':records[0]['observed_at'] if records else checkpoint.get('finished_at'),
             'row_count':len(lines),'original_file':f'originals/{doc_id}.bin','original_sha256':raw_hash,
             'rows_file':f'rows/{doc_id}.jsonl','rows_sha256':sha(serialized),
             'content_type':checkpoint.get('content_type'),'compression':checkpoint.get('compression')}
        manifest['documents'].append(doc);prepared.append((doc,raw,serialized))
    # All files are generated outside a database transaction and published manifest last.
    destination.mkdir(parents=True,mode=0o700)
    for doc,raw,serialized in prepared:
        private_write(destination/doc['original_file'],raw)
        private_write(destination/doc['rows_file'],serialized)
    private_write(destination/'manifest.json',(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n').encode())
    return manifest
