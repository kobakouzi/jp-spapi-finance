"""Run with python -B -m jp_spapi_finance.cli. Default is offline dry-run."""
import argparse
import json
from pathlib import Path
from .core import TARGET,REPORTS,finances_plan,report_plan,now,reconcile,initialize

def main():
    p=argparse.ArgumentParser()
    p.add_argument('command',choices=['plan','probe','fetch-finances','fetch-report','reconcile'])
    p.add_argument('--start',default='2026-10-31T15:00:00+00:00')
    p.add_argument('--end',default='2026-11-07T15:00:00+00:00')
    p.add_argument('--order-id');p.add_argument('--kind',choices=list(REPORTS),default='orders')
    p.add_argument('--max-calls',type=int,default=12);p.add_argument('--max-pages',type=int,default=8)
    p.add_argument('--live',action='store_true');p.add_argument('--output',type=Path)
    a=p.parse_args();root=Path.cwd().resolve()
    from .config import db_path as _db_path
    db_path=_db_path(root)
    if a.command=='plan' or (a.command!='reconcile' and not a.live):
        out={'mode':'DRY_RUN','network_calls':0,'db_writes':0,'target':TARGET,
             'finances':finances_plan(a.start,a.end,order_id=a.order_id),
             'reports':[report_plan(k,a.start,a.end) for k in REPORTS],
             'required_roles':{'finances':'Finance and Accounting','ledger':'Amazon Fulfillment',
                'orders_returns_reimbursements_removals':'Pricing or Amazon Fulfillment (report-specific)'},
             'secrets_included':False}
    elif a.command=='reconcile':
        # Reconciliation is read-only; tables must already have been migrated.
        import sqlite3
        db=sqlite3.connect('file:'+str(db_path)+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
        try:out=reconcile(db)
        finally:db.close()
    else:
        from .client import Client,Stopped,run_lock
        if not 1<=a.max_calls<=100 or not 1<=a.max_pages<=50:raise ValueError('Invalid local cap')
        with run_lock(db_path):
            c=Client(root,max_calls=a.max_calls)
            out={'observed_at':now(),'environment':'PRODUCTION_FE_JP','account_fingerprint':c.account_key}
            try:
                if a.command=='probe':
                    c.authenticate();out['lwa_refresh']='SUCCESS'
                    plan=finances_plan(a.start,a.end)
                    try:
                        data,key=c.call(plan)
                        out['finances']={'status':'AUTHORIZED','request_key':key,'transaction_count':len((data.get('payload') or {}).get('transactions',[])),
                           'has_next_page':bool((data.get('payload') or {}).get('nextToken'))}
                        with c.db:
                            from .core import store_transactions
                            store_transactions(c.db,data.get('payload') or {},key,c.account_key)
                    except Stopped as e:out['finances']={'status':str(e)}
                    try:
                        data,key=c.call({'operation':'amazon_reports_list','method':'GET',
                           'path':'/reports/2021-06-30/reports','params':{'reportTypes':','.join(REPORTS.values()),
                           'marketplaceIds':'A1VC38T7YXB528','pageSize':10}})
                        out['reports']={'status':'LIST_AUTHORIZED','report_count':len(data.get('reports',[])),'has_next_page':bool(data.get('nextToken')),'request_key':key}
                    except Stopped as e:out['reports']={'status':str(e)}
                elif a.command=='fetch-finances':out['result']=c.finances(finances_plan(a.start,a.end,order_id=a.order_id),max_pages=a.max_pages)
                elif a.command=='fetch-report':out['result']=c.report(report_plan(a.kind,a.start,a.end))
            except Stopped as e:out['stopped']=str(e)
            finally:
                out.update(network_calls=c.calls,lwa_calls=c.auth_calls,download_calls=c.download_calls)
                c.close()
    if a.output:
        a.output.parent.mkdir(parents=True,exist_ok=True)
        a.output.write_text(json.dumps(out,ensure_ascii=False,indent=2))
    print(json.dumps(out,ensure_ascii=False,indent=2))
if __name__=='__main__':main()
