"""Offline mode: import reports downloaded by hand from Seller Central.

No SP-API registration, credentials or network access is needed. Files are
classified by their header row, stored with the same evidence tables as the
API path, and summarized per month. Unknown values stay null, never zero.
"""
import csv
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .core import REPORTS, SETTLEMENT_REPORT, decode_document, import_report, initialize
from . import external_statements

JST = timezone(timedelta(hours=9))

# Required header columns per kind. Japanese and English variants are both
# accepted; a file must match exactly one kind or be given an explicit --kind.
SIGNATURES = {
    'statement': [external_statements.REQUIRED],
    'reimbursements': [{'承認日', '返金 ID'}, {'approval-date', 'reimbursement-id'}],
    'returns': [{'返品日', '注文番号'}, {'return-date', 'order-id', 'detailed-disposition'}],
    'removals': [{'依頼日', '依頼番号'}, {'request-date', 'order-id', 'removal-fee'}],
    'removal_shipments': [{'shipment-date', 'carrier', 'tracking-number'}],
    'ledger': [{'Date', 'FNSKU', 'Event Type'}],
    'orders': [{'amazon-order-id', 'purchase-date'}],
    'settlement': [{'settlement-id', 'amount-description'}],
}
KINDS = list(SIGNATURES)
# Column holding the business date of each row, after core's header aliases.
DATE_COLUMN = {'reimbursements': 'approval-date', 'returns': 'return-date', 'removals': 'request-date',
               'removal_shipments': 'shipment-date', 'ledger': 'Date', 'orders': 'purchase-date',
               'settlement': 'posted-date', 'statement': '日付/時間'}
# Money columns of the payments date-range report that are summed when present.
STATEMENT_MONEY = ['商品売上', '商品の売上税', '配送料', '配送料の税金', 'ギフト包装手数料',
                   'ギフト包装クレジットの税金', 'Amazonポイントの費用', 'プロモーション割引額',
                   'プロモーション割引の税金', '源泉徴収税を伴うマーケットプレイス', '手数料', 'FBA 手数料',
                   'トランザクションに関するその他の手数料', 'その他', '合計']


def _header_rows(text):
    first = text.splitlines()[0] if text.splitlines() else ''
    delimiter = '\t' if '\t' in first else ','
    return list(csv.reader(io.StringIO(text), delimiter=delimiter))


def detect(content):
    """Return the single matching kind, or raise when none or several match."""
    text = decode_document(content)
    rows = _header_rows(text)[:20]
    found = set()
    for kind, signatures in SIGNATURES.items():
        for row in rows:
            cells = {c.strip() for c in row}
            if any(sig.issubset(cells) for sig in signatures):
                found.add(kind)
    if len(found) != 1:
        raise ValueError('Cannot identify report type' + (f' (candidates: {sorted(found)})' if found else '')
                         + '; pass --kind explicitly')
    return found.pop()


def parse_day(value):
    """Accept 2026-11-01, 2026/11/01 10:00:00 JST, 2026-11-01T00:00:00+00:00 and similar."""
    value = (value or '').strip()
    if len(value) < 10:
        return None
    try:
        if 'T' in value and ('+' in value[10:] or value.endswith('Z')):
            return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(JST).date()
        return datetime.strptime(value[:10].replace('/', '-'), '%Y-%m-%d').date()
    except ValueError:
        return None


def amount(value):
    """Parse a yen figure such as "-1,234" or "1234.0". Blank or text is None."""
    text = (value or '').strip().replace(',', '').replace('¥', '').replace('￥', '')
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _period(days):
    if not days:
        raise ValueError('No dates found in the file; pass --start and --end')
    start = datetime.combine(min(days), datetime.min.time(), JST)
    end = datetime.combine(max(days) + timedelta(days=1), datetime.min.time(), JST)
    return start.isoformat(), end.isoformat()


def import_file(db, path, *, kind=None, start=None, end=None):
    path = Path(path)
    content = path.read_bytes()
    kind = kind or detect(content)
    if kind not in SIGNATURES:
        raise ValueError('Unknown kind')
    text = decode_document(content)
    if kind == 'statement':
        _, _, rows = external_statements.parse_csv(content)
        days = [parse_day(r['raw_fields'].get(DATE_COLUMN[kind])) for r in rows]
        if not (start and end):
            start, end = _period([d for d in days if d])
        result = external_statements.record(db, path, start, end, apply=True)
        return {'file': path.name, 'kind': kind, 'rows': result['row_count'], 'reused': result['reused'],
                'period': [start, end], 'network_calls': 0}
    report_type = SETTLEMENT_REPORT if kind == 'settlement' else REPORTS[kind]
    if not (start and end):
        rows = list(csv.DictReader(io.StringIO(text), delimiter='\t' if '\t' in text.splitlines()[0] else ','))
        column = DATE_COLUMN[kind]
        localized = {'reimbursements': '承認日', 'returns': '返品日', 'removals': '依頼日'}.get(kind)
        days = [parse_day(r.get(column) or (r.get(localized) if localized else None)) for r in rows]
        start, end = _period([d for d in days if d])
    file_hash = hashlib.sha256(content).hexdigest()
    result = import_report(db, content, report_id='manual:' + file_hash, document_id='manual-file:' + file_hash,
                           report_type=report_type, start=start, end=end)
    return {'file': path.name, 'kind': kind, 'rows': result['rows'], 'reused': result['reused'],
            'period': [start, end], 'network_calls': 0}


def _add(bucket, key, value):
    """Sum into bucket[key]; once any value is unknown the total becomes None."""
    if key in bucket and bucket[key] is None:
        return
    if value is None:
        bucket[key] = None
    else:
        bucket[key] = bucket.get(key, Decimal('0')) + value


def _unique(rows_by_document):
    """Rows identical across overlapping files are counted once per occurrence.

    For each distinct row, keep the largest number of times it appears in any
    single file, so two overlapping downloads never double a month.
    """
    best = {}
    for rows in rows_by_document:
        seen = {}
        for row in rows:
            key = json.dumps(row, ensure_ascii=False, sort_keys=True)
            seen[key] = seen.get(key, 0) + 1
        for key, count in seen.items():
            best[key] = max(best.get(key, 0), count)
    for key, count in best.items():
        row = json.loads(key)
        for _ in range(count):
            yield row


def summary(db):
    out = {'statement_by_month': {}, 'reimbursements_by_month': {}, 'returns_by_month': {},
           'removal_fees_by_month': {}, 'unparsed_rows': 0,
           'notes': ['Amounts are summed as printed in the files; unknown values make that total null.',
                     'Rows repeated across overlapping downloads are counted once.',
                     'Returns are item movements, not proof that a refund was paid.',
                     'Not accounting or tax advice.']}
    has_statements = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='amazon_finance_external_statements'").fetchone()
    if has_statements:
        docs = [[r['raw_fields'] for r in json.loads(d['rows_json'])]
                for d in db.execute('SELECT rows_json FROM amazon_finance_external_statements')]
        for fields in _unique(docs):
            day = parse_day(fields.get('日付/時間'))
            if not day:
                out['unparsed_rows'] += 1
                continue
            month = out['statement_by_month'].setdefault(day.strftime('%Y-%m'), {})
            group = month.setdefault(fields.get('トランザクションの種類') or '(blank)', {'rows': 0})
            group['rows'] += 1
            status = fields.get('トランザクションのステータス')
            if status:
                group.setdefault('statuses', {})
                group['statuses'][status] = group['statuses'].get(status, 0) + 1
            for column in STATEMENT_MONEY:
                if column in fields:
                    _add(group, column, amount(fields[column]))
    by_type = {}
    for r in db.execute('SELECT report_id, report_type, payload FROM amazon_finance_report_rows'):
        payload = json.loads(r['payload'])
        payload.pop('_original_report_row', None)
        by_type.setdefault(r['report_type'], {}).setdefault(r['report_id'], []).append(payload)
    rules = [(REPORTS['reimbursements'], 'reimbursements_by_month', 'approval-date', 'amount-total'),
             (REPORTS['removals'], 'removal_fees_by_month', 'request-date', 'removal-fee'),
             (REPORTS['returns'], 'returns_by_month', 'return-date', None)]
    for report_type, name, date_key, money_key in rules:
        for row in _unique(by_type.get(report_type, {}).values()):
            day = parse_day(row.get(date_key))
            if not day:
                out['unparsed_rows'] += 1
                continue
            month = out[name].setdefault(day.strftime('%Y-%m'), {'rows': 0})
            month['rows'] += 1
            if money_key:
                _add(month, 'amount_jpy', amount(row.get(money_key)))
            else:
                reason = row.get('reason') or '(blank)'
                month.setdefault('reasons', {})
                month['reasons'][reason] = month['reasons'].get(reason, 0) + 1
    return json.loads(json.dumps(out, default=str, ensure_ascii=False))


def connect(db_path):
    return initialize(db_path)
