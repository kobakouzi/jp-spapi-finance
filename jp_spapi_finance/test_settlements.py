import json
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,MagicMock
from .core import initialize,import_report,SETTLEMENT_REPORT,digest,encode
from .settlements import export_package,sha,row_amount
from .external_statements import record,append_package,parse_csv
from .settlement_sync import list_all,archive_all

class SettlementHandoffTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
  self.db=initialize(':memory:');self.addCleanup(self.db.close)
  x=patch.object(socket.socket,'connect',side_effect=AssertionError('No fixture network'));x.start();self.addCleanup(x.stop)
 def package(self,rid='r1',reordered=False):
  header='settlement-id\tcurrency\tamount\tamount-description\tsku\n'
  rows=['s1\tJPY\t\t\t\n','s1\t\t-500\tFBAInboundTransportationFee\t\n','s1\t\t-500\tFBAInboundTransportationFee\t\n','s1\t\t1000\tPrincipal\tSKU\n']
  if reordered:rows=[rows[0],rows[3],rows[1],rows[2]]
  data=(header+''.join(rows)).encode();docid='document-'+rid
  folder=self.root/'.spapi_finance/finance_documents';folder.mkdir(parents=True,exist_ok=True)
  p=folder/(digest(docid)+'.bin');p.write_bytes(data);p.with_suffix('.json').write_text(json.dumps({'status':'DOWNLOADED','finished_at':'2026-11-10T00:00:00Z','compression':None}))
  meta={'reportId':rid,'reportDocumentId':docid,'reportType':SETTLEMENT_REPORT,'dataStartTime':'2026-09-01T00:00:00Z','dataEndTime':'2026-09-08T00:00:00Z'}
  import_report(self.db,data,report_id=rid,document_id=docid,report_type=SETTLEMENT_REPORT,start=meta['dataStartTime'],end=meta['dataEndTime'])
  dest=self.root/('package-'+rid)
  export_package(self.db,self.root,dest,listing={'listing_complete':True,'observed_at':'2026-11-10T00:00:00Z','reports':[meta]},account_ref='fixture-account')
  return dest
 def test_incomplete_listing_refused(self):
  with self.assertRaisesRegex(ValueError,'Listing incomplete'):export_package(self.db,self.root,self.root/'no',listing={'listing_complete':False},account_ref='x')
 def test_missing_report_refused(self):
  meta={'reportId':'missing','reportType':SETTLEMENT_REPORT,'dataStartTime':'2026-01-01T00:00:00Z'}
  with self.assertRaisesRegex(ValueError,'Missing'):export_package(self.db,self.root,self.root/'no',listing={'listing_complete':True,'observed_at':'now','reports':[meta]},account_ref='x')
 def extra_package(self):
  p=self.package();f=self.root/'external.csv'
  f.write_text('"指定のない場合、単位は円"\n日付/時間,決済番号,トランザクションの種類,注文番号,SKU,合計,トランザクションのステータス,説明\n2026/07/20 10:00:00 JST,s1,サービス料金,,,"-500",留保中,原文の文字化け\ufffd\n',encoding='utf-8')
  a=record(self.db,f,'2026-01-01T00:00:00+09:00','2026-11-10T00:00:00+09:00',apply=True)
  self.assertEqual(a['row_count'],1)
  append_package(self.db,p,'fixture-account')
  return p,f
 def test_external_original_preserved_with_review_flag(self):
  p,f=self.extra_package();columns,preamble,rows=parse_csv(f.read_bytes())
  self.assertEqual(rows[0]['source_text_issues'],['説明'])
  self.assertTrue(record(self.db,f,'2026-01-01T00:00:00+09:00','2026-11-10T00:00:00+09:00')['reused'])
 def test_unknown_external_schema_held(self):
  with self.assertRaisesRegex(ValueError,'schema'):parse_csv(b'unknown,head\n1,2\n')
 def test_reports_pagination_token_only_even_on_empty_page(self):
  c=MagicMock();c.call.side_effect=[({'reports':[],'nextToken':'t'},'r1'),({'reports':[{'reportId':'r'}]},'r2')]
  d=list_all(c,as_of='2026-11-10T00:00:00Z');self.assertTrue(d['listing_complete']);self.assertEqual(c.call.call_args_list[1].args[0]['params'],{'nextToken':'t'})
 def test_sync_partial_listing_makes_no_download(self):
  c=MagicMock()
  with self.assertRaises(ValueError):archive_all(c,{'listing_complete':False},self.root/'state.json')
  c.download_report.assert_not_called()
 def test_unknown_and_nonjpy_amounts_stay_unknown(self):
  self.assertEqual(row_amount('100','USD'),(None,'NON_JPY_OR_UNKNOWN_CURRENCY'))
  self.assertEqual(row_amount('10,00','JPY'),(None,'AMOUNT_REQUIRES_REVIEW'))
  self.assertEqual(row_amount('-1,234.00','JPY'),('-1234.00','OBSERVED_ACTUAL_EVIDENCE'))
  self.assertEqual(row_amount('','JPY'),(None,'NO_AMOUNT'))
if __name__=='__main__':unittest.main()

class LegacyStatementTest(unittest.TestCase):
 def test_empty_legacy_original_retained(self):
  with tempfile.TemporaryDirectory() as t:
   f=Path(t)/'old.csv';f.write_text('日付/時間,決済番号,トランザクションの種類,注文番号,SKU,合計\n')
   c=sqlite3.connect(':memory:')
   r=record(c,f,'2024-01-01T00:00:00+09:00','2025-01-01T00:00:00+09:00',apply=True)
   self.assertEqual(r['row_count'],0)
   self.assertEqual(c.execute('select source_kind from amazon_finance_external_statements').fetchone()[0],'SELLER_CENTRAL_DATE_RANGE_LEGACY_SETTLED')
   c.close()
