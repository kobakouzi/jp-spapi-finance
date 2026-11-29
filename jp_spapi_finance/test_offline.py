import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import offline

STATEMENT_HEADER = ('"指定のない場合、単位は円"\n'
                    '日付/時間,決済番号,トランザクションの種類,注文番号,SKU,説明,商品売上,手数料,FBA 手数料,合計,トランザクションのステータス\n')


def statement(*rows):
    return (STATEMENT_HEADER + ''.join(rows)).encode('utf-8')


ORDER_OCT = '2026/10/03 10:00:00 JST,s1,注文,111-0000000-0000001,SAMPLE-SKU-0001,商品,"3,000",-300,-400,"2,300",発表済み\n'
ORDER_NOV = '2026/11/02 09:00:00 JST,s2,注文,111-0000000-0000002,SAMPLE-SKU-0001,商品,"5,000",-500,-400,"4,100",発表済み\n'
REFUND_NOV = '2026/11/05 12:00:00 JST,s2,返金,111-0000000-0000002,SAMPLE-SKU-0001,商品,"-5,000",400,0,"-4,600",発表済み\n'
REIMB = ('承認日,返金 ID,ケース ID,Amazon注文番号,理由,SKU,FNSKU,ASIN,商品名,コンディション,通貨単位,'
         '商品あたりの返金額,合計返金額,数量\n'
         '2026-11-10,r1,,,出荷時の破損,SAMPLE-SKU-0001,X000EXAMPL,B0EXAMPLE1,サンプル,新品,JPY,1000,1000,1\n').encode()
RETURNS = ('返品日,注文番号,出品者SKU,ASIN,FNSKU,商品名,数量,FC,商品の状態,理由,ステータス,lpn,お客様のコメント\n'
           '2026-11-06,111-0000000-0000002,SAMPLE-SKU-0001,B0EXAMPLE1,X000EXAMPL,サンプル,1,NRT1,SELLABLE,'
           'UNWANTED_ITEM,Unit returned to inventory,LPN0000,\n').encode()


TX_HEADER = '"日付","トランザクションステータス","トランザクションの種類","注文番号","商品の詳細","商品価格合計","プロモーション割引合計","Amazon手数料","その他","合計 (JPY)"\n'
TX_ORDER = '"2026/11/02","支払い実行済み","注文に対する支払い","111-0000000-0000003","サンプル商品...","10000","0","-1000","1000","10000"\n'
TX_HELD = '"2026/11/03","留保中","注文に対する支払い","111-0000000-0000004","サンプル商品...","5000","-100","-500","600","5000"\n'
TX_FEE = '"2026/11/03","支払い実行済み","サービス料金","RMVEXAMPLE1","FBA在庫の返送手数料:","0","0","-269","0","-269"\n'


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = offline.connect(self.root / 'finance.sqlite3')
        self.addCleanup(self.db.close)
        guard = patch.object(socket.socket, 'connect', side_effect=AssertionError('network used'))
        guard.start()
        self.addCleanup(guard.stop)

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_detects_each_japanese_kind(self):
        self.assertEqual(offline.detect(statement(ORDER_OCT)), 'statement')
        self.assertEqual(offline.detect(REIMB), 'reimbursements')
        self.assertEqual(offline.detect(RETURNS), 'returns')
        self.assertEqual(offline.detect('依頼日,依頼番号,出品者SKU\n'.encode('cp932')), 'removals')

    def test_unknown_header_requires_explicit_kind(self):
        with self.assertRaisesRegex(ValueError, '--kind'):
            offline.detect(b'foo,bar\n1,2\n')

    def test_statement_monthly_summary(self):
        offline.import_file(self.db, self.write('oct_nov.csv', statement(ORDER_OCT, ORDER_NOV, REFUND_NOV)))
        s = offline.summary(self.db)['statement_by_month']
        self.assertEqual(s['2026-10']['注文']['合計'], '2300')
        self.assertEqual(s['2026-11']['注文']['商品売上'], '5000')
        self.assertEqual(s['2026-11']['返金']['合計'], '-4600')
        self.assertEqual(s['2026-11']['注文']['statuses'], {'発表済み': 1})

    def test_overlapping_downloads_are_not_double_counted(self):
        offline.import_file(self.db, self.write('a.csv', statement(ORDER_OCT, ORDER_NOV)))
        offline.import_file(self.db, self.write('b.csv', statement(ORDER_NOV, REFUND_NOV)))
        s = offline.summary(self.db)['statement_by_month']
        self.assertEqual(s['2026-11']['注文']['rows'], 1)
        self.assertEqual(s['2026-11']['注文']['合計'], '4100')

    def test_same_file_twice_is_reused(self):
        path = self.write('a.csv', statement(ORDER_OCT))
        self.assertFalse(offline.import_file(self.db, path)['reused'])
        self.assertTrue(offline.import_file(self.db, path)['reused'])

    def test_unknown_amount_makes_total_null_not_zero(self):
        broken = ORDER_NOV.replace('"4,100"', '不明')
        offline.import_file(self.db, self.write('a.csv', statement(ORDER_OCT, broken)))
        s = offline.summary(self.db)['statement_by_month']
        self.assertIsNone(s['2026-11']['注文']['合計'])
        self.assertEqual(s['2026-10']['注文']['合計'], '2300')

    def test_reimbursements_and_returns(self):
        r1 = offline.import_file(self.db, self.write('reimb.csv', REIMB))
        r2 = offline.import_file(self.db, self.write('returns.csv', RETURNS))
        self.assertEqual((r1['kind'], r1['rows'], r2['kind'], r2['rows']), ('reimbursements', 1, 'returns', 1))
        s = offline.summary(self.db)
        self.assertEqual(s['reimbursements_by_month']['2026-11'], {'rows': 1, 'amount_jpy': '1000'})
        self.assertEqual(s['returns_by_month']['2026-11']['reasons'], {'UNWANTED_ITEM': 1})

    def test_period_inferred_in_jst(self):
        r = offline.import_file(self.db, self.write('a.csv', statement(ORDER_OCT, ORDER_NOV)))
        self.assertEqual(r['period'], ['2026-10-03T00:00:00+09:00', '2026-11-03T00:00:00+09:00'])

    def test_transaction_view_download(self):
        data = (TX_HEADER + TX_ORDER + TX_HELD + TX_FEE + TX_FEE).encode('utf-8')
        self.assertEqual(offline.detect(data), 'transactions')
        r = offline.import_file(self.db, self.write('tx.csv', data))
        self.assertEqual((r['rows'], r['period']), (4, ['2026-11-02T00:00:00+09:00', '2026-11-04T00:00:00+09:00']))
        month = offline.summary(self.db)['transactions_by_month']['2026-11']
        self.assertEqual(month['注文に対する支払い']['合計 (JPY)'], '15000')
        self.assertEqual(month['注文に対する支払い']['statuses'], {'支払い実行済み': 1, '留保中': 1})
        # Two identical fee lines in one file are both real and both counted.
        self.assertEqual((month['サービス料金']['rows'], month['サービス料金']['合計 (JPY)']), (2, '-538'))
        self.assertTrue(offline.import_file(self.db, self.write('tx.csv', data))['reused'])

    def test_real_world_header_variants(self):
        # Returns downloads arrive in Shift_JIS with ISO timestamps; reimbursements
        # use lowercase sku/fnsku plus extra quantity columns and can be negative.
        returns = ('"返品日","注文番号","出品者SKU","ASIN","FNSKU","商品名","数量","FC","商品の状態","理由","lpn","お客様のコメント"\n'
                   '"2026-11-27T13:34:52+09:00","111-0000000-0000005","SAMPLE-SKU-0001","B0EXAMPLE1","X000EXAMPL",'
                   '"サンプル","1","HND3","欠陥品・不良品","欠陥品・不良品","LPN0001",\n').encode('cp932')
        reimb = ('"承認日","返金 ID","ケース ID","Amazon注文番号","理由","sku","fnsku","ASIN","商品名","コンディション","通貨単位",'
                 '"商品あたりの返金額","合計返金額","数量","quantity-reimbursed-inventory","quantity-reimbursed-total"\n'
                 '"2026-11-22T21:55:19+09:00","1",,"","出荷時の商品破損","SAMPLE-SKU-0001","X000EXAMPL","B0EXAMPLE1","サンプル","新品","JPY","13000.00","13000.00","1",,"1"\n'
                 '"2026-11-19T22:34:11+09:00","2",,,"Payment_Retraction","SAMPLE-SKU-0001","X000EXAMPL","B0EXAMPLE1","サンプル","新品","JPY","-10095.00","-10095.00","-1",,"-1"\n').encode()
        self.assertEqual(offline.import_file(self.db, self.write('r.csv', returns))['kind'], 'returns')
        self.assertEqual(offline.import_file(self.db, self.write('m.csv', reimb))['rows'], 2)
        s = offline.summary(self.db)
        self.assertEqual(s['returns_by_month']['2026-11']['reasons'], {'欠陥品・不良品': 1})
        self.assertEqual(s['reimbursements_by_month']['2026-11']['amount_jpy'], '2905.00')

    def test_amount_parser(self):
        self.assertEqual(str(offline.amount('"-1,234"'.strip('"'))), '-1234')
        self.assertIsNone(offline.amount(''))
        self.assertIsNone(offline.amount('NaN'))


class OfflineCliTest(unittest.TestCase):
    def test_cli_import_and_summary_without_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'a.csv').write_bytes(statement(ORDER_OCT))
            env = {'PATH': '/usr/bin:/bin', 'SPAPI_FINANCE_HOME': str(Path(tmp, 'data'))}
            project = str(Path(__file__).resolve().parents[1])
            run = lambda *args: subprocess.run(
                [sys.executable, '-B', '-m', 'jp_spapi_finance.cli', *args], cwd=tmp, env={**env, 'PYTHONPATH': project},
                capture_output=True, text=True, check=True)
            imported = json.loads(run('import-csv', 'a.csv').stdout)
            self.assertEqual(imported['imported'][0]['kind'], 'statement')
            summary = json.loads(run('summary').stdout)
            self.assertEqual(summary['statement_by_month']['2026-10']['注文']['合計'], '2300')


if __name__ == '__main__':
    unittest.main()
