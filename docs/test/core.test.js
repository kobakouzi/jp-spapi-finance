// Run: node docs/test/core.test.js  (extracts the page's script; no browser needed)
const fs = require("fs"), path = require("path"), assert = require("assert");
const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
const src = html.match(/<script>([\s\S]*)<\/script>/)[1];
const m = { exports: {} }; new Function("module", "TextDecoder", src)(m, TextDecoder);
const Core = m.exports;
const enc = s => new TextEncoder().encode(s);

const TX = '"日付","トランザクションステータス","トランザクションの種類","注文番号","商品の詳細","商品価格合計","プロモーション割引合計","Amazon手数料","その他","合計 (JPY)"\n' +
  '"2026/11/02","支払い実行済み","注文に対する支払い","111-0000000-0000003","サンプル","10000","0","-1000","1000","10000"\n' +
  '"2026/11/03","留保中","注文に対する支払い","111-0000000-0000004","サンプル, カンマ入り","5000","-100","-500","600","5000"\n' +
  '"2026/11/03","支払い実行済み","サービス料金","RMV1","FBA在庫の返送手数料:","0","0","-269","0","-269"\n' +
  '"2026/11/03","支払い実行済み","サービス料金","RMV1","FBA在庫の返送手数料:","0","0","-269","0","-269"\n';
const REIMB = '"承認日","返金 ID","ケース ID","Amazon注文番号","理由","sku","fnsku","ASIN","商品名","コンディション","通貨単位","商品あたりの返金額","合計返金額","数量"\n' +
  '"2026-11-22T21:55:19+09:00","1",,"","出荷時の商品破損","S","X","B","n","新品","JPY","13000.00","13000.00","1"\n' +
  '"2026-11-19T22:34:11+09:00","2",,,"Payment_Retraction","S","X","B","n","新品","JPY","-10095.00","-10095.00","-1"\n';

const tx = Core.load("tx.csv", enc(TX));
assert.strictEqual(tx.kind, "transactions");
assert.strictEqual(tx.records.length, 4);
const reimb = Core.load("r.csv", enc(REIMB));
assert.strictEqual(reimb.kind, "reimbursements");
let s = Core.summarize([tx, reimb]);
const nov = s.ledger["2026-11"].types;
assert.strictEqual(nov["注文に対する支払い"].money["合計 (JPY)"], 1500000);
assert.deepStrictEqual(nov["注文に対する支払い"].statuses, { "支払い実行済み": 1, "留保中": 1 });
assert.strictEqual(nov["サービス料金"].rows, 2, "identical lines within one file are both real");
assert.strictEqual(s.reimbursements["2026-11"].amount, 290500);
// Overlapping downloads are not double-counted.
s = Core.summarize([tx, { ...tx }]);
assert.strictEqual(s.ledger["2026-11"].types["注文に対する支払い"].rows, 2);
assert.strictEqual(s.duplicatesSkipped, 4);
// Unknown amounts become null, never zero.
s = Core.summarize([{ kind: "transactions", records: [{ "日付": "2026/11/01", "トランザクションの種類": "注文に対する支払い", "合計 (JPY)": "不明" }] }]);
assert.strictEqual(s.ledger["2026-11"].types["注文に対する支払い"].money["合計 (JPY)"], null);
// Unknown files are rejected rather than guessed.
assert.ok(Core.load("x.csv", enc("a,b\n1,2\n")).error);
assert.strictEqual(Core.cents("-1,234.50"), -123450);
console.log("web core: all tests passed");
