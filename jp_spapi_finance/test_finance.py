import sqlite3
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,MagicMock
from .core import *
from .client import Client,Stopped
from .rate_limit import request_slot, SCHEMA as BUDGET_SCHEMA

class FinanceTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.path=Path(self.tmp.name)/'db.sqlite3';self.db=initialize(self.path);self.addCleanup(self.db.close)
  guard=patch.object(socket.socket,'connect',side_effect=AssertionError('No fixture network'))
  guard.start();self.addCleanup(guard.stop)
 def tx(self,tid='t1',amount='100',status='RELEASED',typ='Shipment'):
  return {'transactionId':tid,'transactionStatus':status,'transactionType':typ,'postedDate':'2026-07-30T00:00:00Z',
   'items':[{'contexts':[{'contextType':'ProductContext','asin':TARGET['asin'],'sku':TARGET['skus'][0]}],
    'breakdowns':[{'breakdownType':'ItemCharges','breakdownAmount':{'currencyCode':'JPY','currencyAmount':amount},
     'breakdowns':[{'breakdownType':'Principal','breakdownAmount':{'currencyCode':'JPY','currencyAmount':amount}}]}]}]}
 def save(self,*tx):
  with self.db:return store_transactions(self.db,{'transactions':list(tx)},'req','acct')
 def test_timezone_window_order_validation(self):
  for a,b in [('2026-01-01','2026-02-01'),('2026-01-01T00:00:00Z','2026-12-01T00:00:00Z')]:
   with self.assertRaises(ValueError):finances_plan(a,b)
  with self.assertRaises(ValueError):finances_plan(order_id='bad')
  self.assertEqual(finances_plan(order_id='123-1234567-1234567')['params']['relatedIdentifierName'],'ORDER_ID')
 def test_nullable_contexts_and_identifiers(self):
  t=self.tx();t['contexts']=None;t['relatedIdentifiers']=None
  self.save(t);self.assertEqual(reconcile(self.db)['finances_totals_jpy']['product_sales'],'100')
 def test_actual_nested_fee_tax_and_item_tax(self):
  t=self.tx();t['items'][0]['breakdowns']=[{'breakdownType':'Commission','breakdowns':[{'breakdownType':'Base','breakdownAmount':{'currencyCode':'JPY','currencyAmount':-100}},{'breakdownType':'Tax','breakdownAmount':{'currencyCode':'JPY','currencyAmount':-10}}]},{'breakdownType':'OurPricePrincipal','breakdownAmount':{'currencyCode':'JPY','currencyAmount':1000}},{'breakdownType':'OurPriceTax','breakdownAmount':{'currencyCode':'JPY','currencyAmount':100}}]
  self.save(t);o=reconcile(self.db)['finances_totals_jpy'];self.assertEqual(o['selling_fees'],'-110');self.assertEqual(o['product_sales'],'1100')
 def test_japanese_reimbursement_csv_is_not_buyer_refund(self):
  data=('承認日,返金 ID,sku,fnsku,ASIN,合計返金額,数量\n2026-09-01,r1,'+TARGET['skus'][0]+',X000EXAMPL,'+TARGET['asin']+',10000,1\n').encode()
  import_report(self.db,data,report_id='rj',document_id='dj',report_type=REPORTS['reimbursements'],start='2026-09-01T00:00:00Z',end='2026-10-01T00:00:00Z')
  o=reconcile(self.db);self.assertEqual(o['report_evidence'][0]['payload']['amount-total'],'10000');self.assertIsNone(o['finances_totals_jpy']['buyer_refunds'])
 def test_deferred_release_distinct_ids_count_once(self):
  a=self.tx('old',status='DEFERRED_RELEASED');b=self.tx('new',status='RELEASED')
  a['relatedIdentifiers']=[{'relatedIdentifierName':'RELEASE_TRANSACTION_ID','relatedIdentifierValue':'new'}]
  b['relatedIdentifiers']=[{'relatedIdentifierName':'DEFERRED_TRANSACTION_ID','relatedIdentifierValue':'old'}]
  self.save(a,b);o=reconcile(self.db);self.assertEqual(o['finances_totals_jpy']['product_sales'],'100');self.assertEqual(len(o['linked_duplicates_excluded']),1)
 def test_conflicting_deferred_release_requires_review(self):
  a=self.tx('old',status='DEFERRED_RELEASED');b=self.tx('new',amount='200')
  a['relatedIdentifiers']=[{'relatedIdentifierName':'RELEASE_TRANSACTION_ID','relatedIdentifierValue':'new'}]
  self.save(a,b);o=reconcile(self.db);self.assertIsNone(o['finances_totals_jpy']['product_sales']);self.assertEqual(o['held'][0]['reason'],'LINKED_TRANSACTION_MONEY_CONFLICT')
 def test_removal_report_join_with_exact_total(self):
  data=('order-id\tsku\tfnsku\torder-status\tremoval-fee\tcurrency\nRMVEXAMPLE1\t'+TARGET['skus'][0]+'\tX000EXAMPL\tCompleted\t310\tJPY\n').encode()
  import_report(self.db,data,report_id='rem',document_id='doc',report_type=REPORTS['removals'],start='2026-08-01T00:00:00Z',end='2026-10-01T00:00:00Z')
  t=self.tx('removal',typ='ServiceFee');t['description']='FBARemoval';t['totalAmount']={'currencyCode':'JPY','currencyAmount':-310};t['relatedIdentifiers']=[{'relatedIdentifierName':'ORDER_ID','relatedIdentifierValue':'RMVEXAMPLE1'}]
  t['items'][0]['contexts']=None;t['items'][0]['breakdowns']=[{'breakdownType':'FBARemovalFee','breakdownAmount':{'currencyCode':'JPY','currencyAmount':-310}}]
  self.save(t);o=reconcile(self.db);self.assertEqual(o['finances_totals_jpy']['removal_disposal_fees'],'-310');self.assertTrue(o['financial_evidence'][0]['report_evidence_ids'])
 def test_unidentified_inbound_item_is_held(self):
  t=self.tx();t['items'][0]['contexts']=[{'contextType':'ProductContext','asin':None,'sku':None}]
  self.save(t);o=reconcile(self.db);self.assertTrue(o['held']);self.assertIsNone(o['finances_totals_jpy']['inbound_fees'])
 def test_settlement_is_read_only_and_never_added_twice(self):
  data=b'settlement-id\torder-id\tamount-description\tamount\tsku\nsettle\tFBA15EXAMPLE\tFBAInboundTransportationFee\t-500\t\n'
  import_report(self.db,data,report_id='s',document_id='d',report_type=SETTLEMENT_REPORT,start='2026-07-26T00:00:00Z',end='2026-07-28T00:00:00Z')
  with self.assertRaises(ValueError):report_plan('settlements','2026-07-26T00:00:00Z','2026-07-28T00:00:00Z')
  self.assertIsNone(reconcile(self.db)['finances_totals_jpy']['inbound_fees'])
 def test_report_retention_stops_before_auth(self):
  c=object.__new__(Client)
  with self.assertRaisesRegex(ValueError,'RETENTION_90'):
   c.call({'operation':'amazon_reports_list','method':'GET','path':'/reports/2021-06-30/reports','params':{'createdSince':'2020-01-01T00:00:00Z'}})
 def test_account_rotation_does_not_duplicate_transactions(self):
  t=self.tx();t['sellingPartnerMetadata']={'sellingPartnerId':'fixture-seller','marketplaceId':MARKETPLACE}
  with self.db:
   store_transactions(self.db,{'transactions':[t]},'r1','old-auth-fingerprint')
   store_transactions(self.db,{'transactions':[t]},'r2','new-auth-fingerprint')
  self.assertEqual(reconcile(self.db)['finances_totals_jpy']['product_sales'],'100')
 def test_report_allowlist(self):
  self.assertEqual(report_plan('ledger','2026-07-01T00:00:00Z','2026-08-01T00:00:00Z')['body']['reportOptions'],{'ASIN':TARGET['asin']})
  with self.assertRaises(ValueError):report_plan('bad','2026-07-01T00:00:00Z','2026-08-01T00:00:00Z')
 def test_replay_and_revision_and_parent_breakdown_no_double(self):
  self.assertEqual(self.save(self.tx()),1);self.assertEqual(self.save(self.tx()),0);self.save(self.tx(amount='110'))
  out=reconcile(self.db);self.assertEqual(out['finances_totals_jpy']['product_sales'],'110');self.assertEqual(len(out['financial_evidence']),1)
 def test_refund_and_reimbursement_separate(self):
  self.save(self.tx(),self.tx('refund','-30',typ='Refund'),self.tx('reimb','10000',typ='FBAInventoryReimbursement'))
  out=reconcile(self.db)['finances_totals_jpy'];self.assertEqual(out['product_sales'],'100');self.assertEqual(out['buyer_refunds'],'-30');self.assertEqual(out['reimbursements'],'10000')
 def test_pending_and_missing_not_zero(self):
  self.save(self.tx(status='DEFERRED'));out=reconcile(self.db);self.assertIsNone(out['finances_totals_jpy']['product_sales']);self.assertTrue(out['held'])
 def test_shared_fee_no_allocation(self):
  t=self.tx();t['items']=[];t['breakdowns']=[{'breakdownType':'FBAInboundTransportationFee','breakdownAmount':{'currencyCode':'JPY','currencyAmount':-1000}}]
  self.save(t);out=reconcile(self.db);self.assertIsNone(out['finances_totals_jpy']['inbound_fees']);self.assertTrue(out['held'])
 def test_mixed_order_only_target(self):
  t=self.tx();other=json.loads(encode(t['items'][0]));other['contexts'][0]['asin']='B000000000';t['items'].append(other)
  self.save(t);self.assertEqual(reconcile(self.db)['finances_totals_jpy']['product_sales'],'100')
 def test_conflicting_identity(self):
  t=self.tx();t['items'][0]['contexts'][0]['sku']='other';self.save(t);self.assertIsNone(reconcile(self.db)['finances_totals_jpy']['product_sales'])
 def test_stable_id_required(self):
  t=self.tx();del t['transactionId']
  with self.assertRaises(ValueError):self.save(t)
 def test_report_replay_never_added_to_finances(self):
  data=('asin\tsku\tamount-total\treimbursement-id\n'+TARGET['asin']+'\t'+TARGET['skus'][0]+'\t10000\tr1\n').encode()
  kw=dict(report_id='r',document_id='d',report_type=REPORTS['reimbursements'],start='2026-09-01T00:00:00Z',end='2026-10-01T00:00:00Z')
  self.assertEqual(import_report(self.db,data,**kw)['rows'],1);self.assertTrue(import_report(self.db,data,**kw)['reused'])
  out=reconcile(self.db);self.assertEqual(len(out['report_evidence']),1);self.assertIsNone(out['finances_totals_jpy']['reimbursements'])
 def test_currency_not_mixed(self):
  t=self.tx();t['items'][0]['breakdowns'][0]['breakdowns'][0]['breakdownAmount']['currencyCode']='USD';self.save(t);self.assertIsNone(reconcile(self.db)['finances_totals_jpy']['product_sales'])
 def test_additive_budgets(self):
  db=sqlite3.connect(self.path)
  with db:db.execute(BUDGET_SCHEMA);db.execute("insert into communication_budgets(operation,min_interval_seconds,window_seconds,max_requests_per_window) values('amazon_pricing',15,60,20)")
  db.close()
  with request_slot('amazon_finances',db_path=self.path):pass
  self.assertEqual(self.db.execute("select min_interval_seconds from communication_budgets where operation='amazon_pricing'").fetchone()[0],15)
 def test_interrupted_holds_success_cache_no_network(self):
  c=object.__new__(Client);c.db=self.db;c.account_key='acct';c.calls=0;c.max_calls=5
  plan=finances_plan('2026-07-01T00:00:00Z','2026-07-02T00:00:00Z');key=digest(['acct',plan,None]);c.authenticate=MagicMock(side_effect=AssertionError('No auth'))
  with self.db:self.db.execute('insert into amazon_finance_requests(request_key,operation,specification,status,started_at) values(?,?,?,?,?)',(key,'amazon_finances',encode(plan),'STARTED',now()))
  with self.assertRaisesRegex(Stopped,'REVIEW_REQUIRED_PRIOR_STARTED'):c.call(plan)
  with self.db:self.db.execute("update amazon_finance_requests set status='SUCCESS',response_json=?",(encode({'payload':{'transactions':[]}}),))
  self.assertEqual(c.call(plan)[0],{'payload':{'transactions':[]}});self.assertEqual(c.calls,0)
 def test_empty_page_paginates(self):
  c=object.__new__(Client);c.db=self.db;c.account_key='acct';c.call=MagicMock(side_effect=[({'payload':{'transactions':[],'nextToken':'n'}},'r1'),({'payload':{'transactions':[self.tx()]}},'r2')])
  p=finances_plan('2026-07-01T00:00:00Z','2026-07-02T00:00:00Z');self.assertEqual(c.finances(p)['status'],'COMPLETE')
  self.assertEqual(c.call.call_args_list[1].args[0]['params'],{**p['params'],'nextToken':'n'})
 def test_allowlist_rejects_mutation(self):
  c=object.__new__(Client)
  with self.assertRaises(ValueError):c.call({'operation':'amazon_finances','method':'DELETE','path':'/finances/2024-06-19/transactions'})
if __name__=='__main__':unittest.main()
