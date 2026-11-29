"""Bounded, resumable SP-API calls using the project's shared budget reservation."""
import fcntl
import gzip
import json
import re
from pathlib import Path
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager
from urllib.parse import urlsplit, quote
import requests
from .rate_limit import request_slot
from . import config as settings
from .core import (MARKETPLACE, REPORTS, READ_REPORT_TYPES, digest, encode, now, initialize,
                   store_transactions, import_report, date)

BASE='https://sellingpartnerapi-fe.amazon.com'
class Stopped(RuntimeError): pass

@contextmanager
def run_lock(db_path):
    p=Path(db_path).parent/'amazon_finance_run.lock'
    with p.open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield

class Client:
    def __init__(self, root, *, db_path=None, max_calls=20, session=None):
        self.root=Path(root).resolve()
        self.db_path=Path(db_path or settings.db_path(self.root))
        self.db=initialize(self.db_path)
        self.max_calls=max_calls;self.calls=0;self.auth_calls=0;self.download_calls=0
        self.session=session or requests.Session();self.access_token=None
        # No credential contents or JWTs are written to evidence/logs.
        # .env is resolved relative to cwd; explicitly require the working root.
        if Path.cwd().resolve()!=self.root: raise ValueError('Run from the working directory')
        self.credentials=settings.load_credentials()
        self.account_key=digest({'lwa_client':self.credentials.get('LWA_CLIENT_ID'),
                                 'refresh':self.credentials.get('SP_API_REFRESH_TOKEN')})[:24]
    def close(self):
        self.db.close();self.session.close()
    def limit(self):
        if self.calls>=self.max_calls: raise Stopped('LOCAL_CALL_CAP_REACHED')
        self.calls+=1
    def authenticate(self):
        if self.access_token:return
        self.limit();self.auth_calls+=1
        with request_slot('amazon_finance_auth',db_path=self.db_path):
            try:
                r=self.session.post('https://api.amazon.com/auth/o2/token',data={
                  'grant_type':'refresh_token','refresh_token':self.credentials['SP_API_REFRESH_TOKEN'],
                  'client_id':self.credentials['LWA_CLIENT_ID'],'client_secret':self.credentials['LWA_CLIENT_SECRET']},timeout=30)
                if r.status_code!=200:raise Stopped('LWA_AUTH_FAILED_HTTP_'+str(r.status_code))
                self.access_token=r.json()['access_token']
            except Stopped:raise
            except Exception:raise Stopped('LWA_AUTH_FAILED_OR_INTERRUPTED') from None
    def call(self,plan, *, refresh_tag=None):
        operation=plan['operation'];method=plan['method'];path=plan['path']
        permitted={
          'amazon_finances':method=='GET' and path=='/finances/2024-06-19/transactions',
          'amazon_reports_list':method=='GET' and path=='/reports/2021-06-30/reports',
          'amazon_reports_create':method=='POST' and path=='/reports/2021-06-30/reports' and plan.get('body',{}).get('reportType') in REPORTS.values(),
          'amazon_reports_get':method=='GET' and bool(re.fullmatch(r'/reports/2021-06-30/reports/[A-Za-z0-9._%-]+',path)),
          'amazon_reports_document':method=='GET' and bool(re.fullmatch(r'/reports/2021-06-30/documents/[A-Za-z0-9._%-]+',path)),
        }
        if not permitted.get(operation):raise ValueError('Non-allowlisted request')
        if operation=='amazon_reports_list' and plan.get('params',{}).get('createdSince'):
            if date(plan['params']['createdSince'])<datetime.now(timezone.utc)-timedelta(days=90):
                raise ValueError('REPORT_RETENTION_90_DAYS_NO_NETWORK')
        if plan.get('body',{}).get('marketplaceIds',[MARKETPLACE])!=[MARKETPLACE]: raise ValueError('Japan only')
        key=digest([self.account_key,plan,refresh_tag])
        prior=self.db.execute('SELECT * FROM amazon_finance_requests WHERE request_key=?',(key,)).fetchone()
        if prior:
            if prior['status']=='SUCCESS':return json.loads(prior['response_json']),key
            raise Stopped('REVIEW_REQUIRED_PRIOR_'+prior['status'])
        self.authenticate()
        self.limit()
        with self.db:
            self.db.execute('INSERT INTO amazon_finance_requests(request_key,operation,specification,status,started_at) VALUES(?,?,?,?,?)',
                 (key,operation,encode(plan),'STARTED',now()))
        try:
            with request_slot(operation,db_path=self.db_path):
                r=self.session.request(method,BASE+path,headers={'x-amz-access-token':self.access_token,
                  'User-Agent':'jp-spapi-finance/0.1','Content-Type':'application/json'},
                  params=plan.get('params'),json=plan.get('body'),timeout=45)
            if not 200<=r.status_code<300:
                code='HTTP_'+str(r.status_code)
                with self.db:self.db.execute('UPDATE amazon_finance_requests SET status=?,finished_at=?,http_status=?,request_id=?,error_code=? WHERE request_key=?',
                    ('FAILED',now(),r.status_code,r.headers.get('x-amzn-RequestId'),code,key))
                raise Stopped(code+'_'+operation)
            payload=r.json()
            # Signed download URLs are temporary credentials; never persist them.
            safe={k:v for k,v in payload.items() if k!='url'}
            with self.db:
                self.db.execute('UPDATE amazon_finance_requests SET status=?,finished_at=?,http_status=?,request_id=?,response_json=? WHERE request_key=?',
                   ('SUCCESS',now(),r.status_code,r.headers.get('x-amzn-RequestId'),encode(safe),key))
            return payload,key
        except Stopped:raise
        except Exception:
            with self.db:self.db.execute('UPDATE amazon_finance_requests SET status=?,finished_at=?,error_code=? WHERE request_key=?',
                      ('INTERRUPTED',now(),'NETWORK_OR_FORMAT_REQUIRES_REVIEW',key))
            raise Stopped('NETWORK_OR_FORMAT_REQUIRES_REVIEW') from None
    def finances(self,plan, *, max_pages=10):
        pages=0;added=0
        seen=set()
        while True:
            data,key=self.call(plan)
            payload=data.get('payload') or {}
            with self.db:added+=store_transactions(self.db,payload,key,self.account_key)
            pages+=1
            token=payload.get('nextToken')
            if not token:return {'status':'COMPLETE','pages':pages,'added_observations':added}
            if token in seen:raise Stopped('PAGINATION_TOKEN_CYCLE')
            seen.add(token)
            if pages>=max_pages:return {'status':'PAGE_CAP_PARTIAL','pages':pages,'added_observations':added}
            plan={**plan,'params':{**plan['params'],'nextToken':token}}
    def report(self,plan):
        created,key=self.call(plan)
        report_id=created['reportId']
        if self.db.execute('SELECT 1 FROM amazon_finance_imports WHERE report_id=?',(report_id,)).fetchone():
            return {'report_id':report_id,'status':'IMPORTED_REUSED'}
        # New time bucket permits a subsequent status poll; never recreates report.
        tag=now()[:16]
        meta,_=self.call({'operation':'amazon_reports_get','method':'GET',
            'path':'/reports/2021-06-30/reports/'+quote(report_id,safe='')},refresh_tag=tag)
        state=meta['processingStatus']
        if state!='DONE':return {'report_id':report_id,'status':state}
        return self.download_report(meta)
    def download_report(self,meta):
        report_id=meta['reportId'];document_id=meta['reportDocumentId'];tag=now()[:16]
        if meta.get('reportType') not in READ_REPORT_TYPES:raise ValueError('Report type not allowed')
        if self.db.execute('SELECT 1 FROM amazon_finance_imports WHERE report_id=?',(report_id,)).fetchone():
            return {'report_id':report_id,'status':'IMPORTED_REUSED'}
        folder=settings.data_dir(self.root)/'finance_documents';folder.mkdir(exist_ok=True,mode=0o700)
        key=digest(document_id);raw=folder/(key+'.bin');checkpoint=folder/(key+'.json')
        if checkpoint.exists():
            state=json.loads(checkpoint.read_text())
            if state['status']!='DOWNLOADED':raise Stopped('DOCUMENT_REVIEW_REQUIRED_'+state['status'])
            content=raw.read_bytes();compression=state.get('compression')
        else:
            spec={'operation':'amazon_reports_document','method':'GET',
                'path':'/reports/2021-06-30/documents/'+quote(document_id,safe='')}
            doc,_=self.call(spec,refresh_tag=tag)
            if 'url' not in doc:raise Stopped('SIGNED_URL_EXPIRED_REQUERY_LATER')
            parts=urlsplit(doc['url'])
            if parts.scheme!='https' or not (parts.hostname and (parts.hostname.endswith('.amazonaws.com') or parts.hostname.endswith('.amazon.com'))):
                raise Stopped('UNEXPECTED_DOCUMENT_HOST')
            self.limit();self.download_calls+=1
            state={'status':'STARTED','report_id':report_id,'document_id':document_id,'started_at':now(),'compression':doc.get('compressionAlgorithm')}
            checkpoint.write_text(encode(state));checkpoint.chmod(0o600)
            try:
                with request_slot('amazon_finance_download',db_path=self.db_path):
                    r=self.session.get(doc['url'],timeout=60,allow_redirects=False)
                if r.status_code!=200:raise Stopped('DOCUMENT_DOWNLOAD_FAILED_HTTP_'+str(r.status_code))
                content=r.content
                if len(content)>50_000_000:raise Stopped('DOCUMENT_SIZE_CAP')
                raw.write_bytes(content);raw.chmod(0o600)
                state.update(status='DOWNLOADED',finished_at=now(),sha256=digest(content.hex()),content_type=r.headers.get('Content-Type'))
                checkpoint.write_text(encode(state));compression=state.get('compression')
            except Exception as e:
                state.update(status='FAILED',error_kind=type(e).__name__);checkpoint.write_text(encode(state))
                raise Stopped('DOCUMENT_DOWNLOAD_REVIEW_REQUIRED_'+type(e).__name__) from None
        try:
            # requests may already decode Content-Encoding; inspect magic before decompressing.
            if compression=='GZIP' and content[:2]==b'\x1f\x8b':content=gzip.decompress(content)
            elif compression not in (None,'GZIP'):raise ValueError('Unsupported compression')
            result=import_report(self.db,content,report_id=report_id,document_id=document_id,
                report_type=meta['reportType'],start=meta['dataStartTime'],end=meta['dataEndTime'])
            return {'report_id':report_id,'status':'IMPORTED',**result}
        except Exception as e:
            raise Stopped('DOCUMENT_FORMAT_REVIEW_REQUIRED_'+type(e).__name__) from None
