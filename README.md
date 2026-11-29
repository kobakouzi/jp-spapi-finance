# jp-spapi-finance

**Amazon.co.jp セラー向け:SP-API の財務データと FBA レポートを、安全に・再開可能に取り込んで突き合わせるツール**
*Resumable, rate-limited collector for Amazon SP-API (Japan) finance transactions and FBA reports, with SQLite-based reconciliation.*

[English below](#english)

## できること

> **プログラミング不要の Web 版**:https://kobakouzi.github.io/jp-spapi-finance/ を開いて CSV を入れるだけ。ファイルはブラウザの外に送信されません(ページ自体が外部通信を禁止しています)。
>
> **関連ツール**:利益計算・原価CSV一括作成・FBA補填のこつ・返品文面ジェネレーター・Chrome拡張は [jp-sedori-tools](https://github.com/kobakouzi/jp-sedori-tools)(Web版:https://kobakouzi.github.io/jp-sedori-tools/)にまとめています。

- **SP-API 登録なしでも使える CSV モード**:セラーセントラルから手でダウンロードしたレポート(ペイメントの日付範囲レポート、補てん、返品、返送など)を読み込み、月別に集計。通信は一切なし
- **API モード**:**Finances API v2024-06-19** の取引(売上・手数料・返金・補てん)を期間または注文番号で取得し、SQLite に保存
- **FBA レポート**(注文・返品・補てん・返送依頼・返送出荷・在庫台帳)を作成・取得・取り込み。日本語 CSV / 英語 TSV の両方に対応
- 取引とレポートを**突き合わせ(reconcile)**。レポートは裏付け扱いで、売上に二重加算しない
- **週次バッチ**:完了した週(JST 月曜0時〜)の5種類のレポートを自動で取り込み、保留が長引くと Webhook(Discord 等)で通知
- 決済レポート(Flat File V2)の取り込み・エクスポート

## 設計方針(なぜ作ったか)

個人・小規模セラーが SP-API を叩くと、「レート制限で止まる」「途中で落ちて同じリクエストを二重送信する」「DEFERRED と RELEASED の行を両方足して売上が倍になる」といった事故が起きがちです。このツールは次を守ります。

- **送信前に記録**:リクエストは送る前に SQLite に予約。失敗・中断したリクエストは人が確認するまで再送しない
- **操作ごとのレート制御**:プロセスをまたいでファイルロック+SQLite で間隔と回数を管理
- **自動リトライなし・呼び出し上限あり**:`--max-calls` を超えると安全停止
- **わからない値は 0 にしない**:不明な金額・カテゴリは `null` のまま保持
- **DEFERRED_RELEASED / RELEASED の重複排除**:明示的な ID リンクと金額内訳の一致がある場合のみ。日付と金額だけでは重複とみなさない
- **秘密情報を残さない**:LWA トークンと署名付き URL はメモリ上のみ。ログや DB に保存しない
- **日本マーケットプレイス(FE エンドポイント)専用**:それ以外は拒否

## 必要なもの

- Python 3.11 以上、`requests`
- API モードのみ:セラーセントラルで登録した SP-API プライベートアプリ(大口出品・プライマリーアカウントが必要。ロール:Finance and Accounting、在庫台帳には Amazon Fulfillment)

## CSV モード(SP-API 登録不要)

```bash
pip install .

# セラーセントラルからダウンロードしたファイルを読み込む(種類はヘッダーから自動判定)
python -B -m jp_spapi_finance.cli import-csv トランザクション.csv 補てんレポート.csv 返品レポート.csv

# 月別の集計を表示
python -B -m jp_spapi_finance.cli summary --output summary.json
```

対応しているファイル(日本語・英語ヘッダーどちらも可):

| 種類 | セラーセントラルでの場所の目安 | 自動判定 |
|---|---|---|
| `transactions` | ペイメント → トランザクション → ダウンロード(CSV) | ○ |
| `statement` | ペイメント → レポートリポジトリ → 日付範囲レポート | ○ |
| `reimbursements` | レポート → フルフィルメント → 補てん | ○ |
| `returns` | レポート → フルフィルメント → 返品 | ○ |
| `removals` | レポート → フルフィルメント → 返送/所有権の放棄依頼の詳細 | ○ |
| `removal_shipments` / `ledger` / `orders` / `settlement` | 英語版ヘッダー | ○ |

- メニュー名・場所はセラーセントラルの変更で変わることがあります。
- 判定できないときは `--kind` で指定してください。
- 期間はファイル内の日付(日本時間)から自動で決めます。指定したいときは `--start` と `--end` を両方付けます。
- 同じファイルを2回読み込んでも二重登録されません。期間が重なる複数ファイルも、同じ行は1回だけ数えます。
- 読めない金額があった月は、その合計を 0 ではなく `null` にします。
- 日付範囲レポートには購入者の市町村・郵便番号が含まれることがあります。データは手元の `.spapi_finance/` にだけ保存され、外部には送りません。

## API モード

## 使い方

```bash
pip install .
cp .env.example .env          # 認証情報を記入(環境変数でも可)
cp target.example.json target.json   # 任意:突き合わせ対象の ASIN/SKU

# 計画だけ表示(通信なし・DB 書き込みなし)
python -B -m jp_spapi_finance.cli plan

# 疎通確認(1日分・最大3リクエスト)
python -B -m jp_spapi_finance.cli probe --live --start 2026-11-01T00:00:00Z --end 2026-11-02T00:00:00Z --max-calls 3

# 取引の取得
python -B -m jp_spapi_finance.cli fetch-finances --live --start ... --end ... --max-pages 10 --max-calls 12
python -B -m jp_spapi_finance.cli fetch-finances --live --order-id 123-1234567-1234567

# レポート(1回目で作成、2回目以降は同じレポートの状態確認)
python -B -m jp_spapi_finance.cli fetch-report --live --kind returns --start ... --end ...

# 保存済みデータの突き合わせ(通信なし・読み取り専用)
python -B -m jp_spapi_finance.cli reconcile --output result.json

# 週次バッチ(直近の完了週)
python -B -m jp_spapi_finance.finance_weekly --live
```

データは作業ディレクトリの `.spapi_finance/` に保存されます(`SPAPI_FINANCE_HOME` で変更可)。週次通知の Webhook URL は `SPAPI_FINANCE_WEBHOOK_URL` か `~/.config/jp-spapi-finance/webhook_url` に置きます。

## テスト

```bash
python -B -m unittest discover -v
```

テストは一時 SQLite とモックだけで動き、実際の通信は行いません。

## 注意

- これは非公式ツールです。Amazon とは無関係です。SP-API の利用規約・データ保護ポリシーに従って使ってください。
- 顧客の個人情報(PII)を含むレポートや RDT(制限付きデータトークン)は扱いません。
- 会計・税務の判断は利用者の責任で行ってください。

---

## English

A small, defensive toolkit for Japanese Amazon sellers who want their **actual** money movements — not estimates — out of SP-API and into a local SQLite database they can audit.

Related: [jp-sedori-tools](https://github.com/kobakouzi/jp-sedori-tools) — browser-only companion tools (profit calculator, bulk cost CSV builder, FBA reimbursement guide, return/claim message templates, Chrome extension).

**Features**
- **CSV mode — no SP-API registration needed**: import reports downloaded by hand from Seller Central (payments transaction view and date-range reports, reimbursements, returns, removals; Japanese or English headers, auto-detected) and get monthly totals. No network calls: `import-csv FILE...`, then `summary`
- Fetch Finances API v2024-06-19 transactions by period or order ID, with full pagination checkpoints
- Create / poll / download / import FBA reports (orders, returns, reimbursements, removal orders & shipments, inventory ledger); Japanese CSV and English TSV headers supported
- Read-only reconciliation that keeps reports as corroborating evidence and never double-counts them into totals
- Weekly batch for the last completed JST week, with optional webhook alerts for stuck reports
- Settlement (Flat File V2) import and immutable export packages

**Safety properties**
- Every request is reserved in SQLite *before* it is sent; failed/interrupted requests are never resent until reviewed
- Per-operation rate limiting shared across processes (file lock + SQLite)
- No automatic retries; hard call caps
- Unknown amounts stay `null`, never zero
- DEFERRED_RELEASED/RELEASED pairs are collapsed only on explicit ID links with matching breakdowns
- LWA tokens and presigned URLs live only in memory
- Japan (FE endpoint) only

Requires Python ≥ 3.11 and `requests`. API mode additionally needs your own SP-API private app (Professional selling account). Licensed under MIT. Not affiliated with Amazon.
