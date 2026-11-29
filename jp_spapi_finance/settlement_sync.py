"""List and archive every available Flat File V2 settlement. No scheduling or accounting writes."""
import argparse
import json
import os
from pathlib import Path
from .core import SETTLEMENT_REPORT,now
from . import config as settings

def write_state(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    tmp=path.with_suffix(path.suffix+'.tmp')
    with tmp.open('w') as f:json.dump(value,f,ensure_ascii=False,indent=2)
    tmp.chmod(0o600);os.replace(tmp,path)

def list_all(client,*,as_of=None,max_pages=20,created_since=None):
    as_of=as_of or now()
    plan={'operation':'amazon_reports_list','method':'GET','path':'/reports/2021-06-30/reports',
          'params':{'reportTypes':SETTLEMENT_REPORT,'pageSize':100,'createdUntil':as_of}}
    if created_since is not None:plan['params']['createdSince']=created_since
    result={'observed_at':as_of,'reports':[],'listing_complete':False,'request_keys':[]};seen=set()
    for _ in range(max_pages):
        d,k=client.call(plan);result['request_keys'].append(k);result['reports'].extend(d.get('reports') or [])
        token=d.get('nextToken')
        if not token:result['listing_complete']=True;break
        if token in seen:raise ValueError('Settlement listing token cycle')
        seen.add(token)
        # Reports pagination requires nextToken to be the only parameter.
        plan={**plan,'params':{'nextToken':token}}
    ids=[r['reportId'] for r in result['reports']]
    if len(ids)!=len(set(ids)):raise ValueError('Duplicate listed report ID requires review')
    return result

def archive_all(client,listing,state_path):
    if not listing.get('listing_complete'):raise ValueError('Incomplete listing')
    state={'started_at':now(),'status':'RUNNING','expected_reports':len(listing['reports']),'reports':{}}
    write_state(state_path,state)
    try:
        for meta in sorted(listing['reports'],key=lambda r:r['dataStartTime']):
            if meta.get('reportType')!=SETTLEMENT_REPORT or meta.get('processingStatus')!='DONE':raise ValueError('Unexpected settlement status/type')
            state['reports'][meta['reportId']]=client.download_report(meta)
            state['observed_at']=now();write_state(state_path,state)
        state.update(status='COMPLETE',completed_at=now())
    except Exception:
        state.update(status='STOPPED_REVIEW_REQUIRED',observed_at=now());write_state(state_path,state)
        raise
    write_state(state_path,state);return state

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--live',action='store_true');p.add_argument('--listing',type=Path,required=True);p.add_argument('--state',type=Path,required=True);p.add_argument('--max-calls',type=int,default=65)
    a=p.parse_args()
    if not a.live:
        print(json.dumps({'mode':'DRY_RUN','network_calls':0,'db_writes':0,'report_type':SETTLEMENT_REPORT,'max_calls':a.max_calls}));return
    if not 2<=a.max_calls<=200:raise ValueError('Local request cap must be 2..200')
    from .client import Client,run_lock
    root=Path.cwd().resolve()
    with run_lock(settings.db_path(root)):
        c=Client(root,max_calls=a.max_calls)
        try:
            if a.listing.exists():listing=json.loads(a.listing.read_text())
            else:listing=list_all(c);write_state(a.listing,listing)
            state=archive_all(c,listing,a.state)
            print(json.dumps({'status':state['status'],'reports':len(state['reports']),'network_calls':c.calls,'lwa_calls':c.auth_calls,'download_calls':c.download_calls}))
        finally:c.close()
if __name__=='__main__':main()
