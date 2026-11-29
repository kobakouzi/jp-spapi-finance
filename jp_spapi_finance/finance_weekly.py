"""Collect the five FBA reports for a completed JST week."""
import argparse
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import re

from .core import digest, report_plan
from . import config as settings

ROOT = Path.cwd().resolve()
JST = timezone(timedelta(hours=9))
KINDS = ('returns', 'reimbursements', 'removals', 'removal_shipments', 'ledger')
COMPLETE = {'IMPORTED', 'IMPORTED_REUSED', 'NO_DATA'}
STOPPED = 'STOPPED_REVIEW_REQUIRED'


def valid_report_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._-]{1,128}', value) is not None


def week_start(value, today):
    monday = today - timedelta(days=today.weekday())
    if value is None:
        return monday - timedelta(weeks=1)
    start = date.fromisoformat(value)
    if (start.isoformat() != value or start.weekday() != 0 or start >= monday
            or (today - start).days > 90):
        raise ValueError('Specify the Monday of a completed week within 90 days (YYYY-MM-DD)')
    return start


def plans_for(start):
    begin = datetime.combine(start, time.min, JST)
    end = begin + timedelta(weeks=1)
    return {k: report_plan(k, begin.isoformat(), end.isoformat(), account_wide=True)
            for k in KINDS}


def entry(status, rows=None):
    return {'status': status, 'rows': rows}


def write_state(path, data):
    # All writers hold the shared finance lock. A killed writer leaves the old file intact.
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data) + '\n', encoding='utf-8')
    tmp.replace(path)


def load_state(path, week):
    if not path.exists():
        return {'week': week, 'reports': {k: entry('NOT_STARTED') for k in KINDS}}
    state = json.loads(path.read_text(encoding='utf-8'))
    reports = state['reports']
    if state['week'] != week or set(reports) != set(KINDS):
        raise ValueError('Invalid weekly state')
    for kind, item in reports.items():
        if set(item) != {'status', 'rows'}:
            raise ValueError('Invalid report entry')
        status, rows = item['status'], item['rows']
        if status in COMPLETE:
            if type(rows) is not int or rows < 0 or (status == 'NO_DATA' and rows):
                raise ValueError('Invalid row count')
        elif status not in {'NOT_STARTED', 'PENDING', STOPPED} or rows is not None:
            raise ValueError('Invalid status')
        if status == 'PENDING' and not valid_report_id(state.get('pending_ids', {}).get(kind)):
            raise ValueError('Missing pending report ID')
    return state


def report_result(client, result):
    status = result['status']
    if status == 'IMPORTED':
        return entry(status, result['rows'])
    if status == 'IMPORTED_REUSED':
        row = client.db.execute(
            'SELECT row_count FROM amazon_finance_imports WHERE report_id=? '
            'ORDER BY observed_at DESC LIMIT 1', (result['report_id'],)
        ).fetchone()
        return entry(status, row['row_count'])
    if status == 'CANCELLED':
        return entry('NO_DATA', 0)
    if status in {'IN_QUEUE', 'IN_PROGRESS'}:
        return entry('PENDING')
    if status == 'FATAL':
        raise RuntimeError('FATAL')
    raise ValueError('Unexpected processing status')


def error_kind(exc):
    # Only known status codes or the exception class, never arbitrary exception text.
    message = str(exc)
    if message == 'FATAL' or re.fullmatch(
        r'(?:HTTP_[0-9]{3}_amazon_reports_(?:create|get|document)|LOCAL_CALL_CAP_REACHED|'
        r'REVIEW_REQUIRED_PRIOR_(?:STARTED|INTERRUPTED|FAILED))', message
    ):
        return message
    return type(exc).__name__


def collect(root, plans, path, result):
    from .client import Client

    state = load_state(path, result['week'])
    reports = state['reports']
    pending_ids = state.setdefault('pending_ids', {})
    first_pending_at = state.setdefault('first_pending_at', {})
    result['reports'] = reports
    marker = path.with_name('REVIEWED')
    stop_marker = path.with_name('STOPPED')
    if stop_marker.exists():
        kind = stop_marker.read_text(encoding='utf-8').strip()
        if kind not in KINDS:
            raise ValueError('Invalid stop marker')
        reports[kind] = entry(STOPPED)
    stopped = [k for k in KINDS if reports[k]['status'] == STOPPED]
    if stopped and not marker.is_file():
        return 'BLOCKED_REVIEW_REQUIRED', False
    marker.unlink(missing_ok=True)  # A review applies only to the preceding stop.
    todo = [k for k in KINDS if k not in stopped and reports[k]['status'] not in COMPLETE]
    client = None
    try:
        for kind in stopped + todo:
            # Arm the stop before even authentication or a minute-bucket status poll.
            # Process death between a request and saving its result requires review.
            stop_marker.write_text(kind + '\n', encoding='utf-8')
            reports[kind] = entry(STOPPED)
            write_state(path, state)
            if client is None:
                client = Client(root, max_calls=result['max_calls'])
                if state.get('account_key', client.account_key) != client.account_key:
                    raise ValueError('Account fingerprint changed')
                state['account_key'] = client.account_key
                write_state(path, state)
            plan = plans[kind]
            if kind in pending_ids:
                key = digest([client.account_key, plan, None])
                checkpoint = client.db.execute(
                    "SELECT response_json FROM amazon_finance_requests WHERE request_key=? AND status='SUCCESS'",
                    (key,)
                ).fetchone()
                if not checkpoint or json.loads(checkpoint['response_json'])['reportId'] != pending_ids[kind]:
                    raise ValueError('Missing or changed create checkpoint')
            response = client.report(plan)
            if not valid_report_id(response.get('report_id')):
                raise ValueError('Invalid report ID')
            reports[kind] = report_result(client, response)
            if reports[kind]['status'] == 'PENDING':
                pending_ids[kind] = response['report_id']
                first_pending_at.setdefault(kind, result['ts'])
            else:
                pending_ids.pop(kind, None)
                first_pending_at.pop(kind, None)
            write_state(path, state)
            stop_marker.unlink()
    finally:
        if client is not None:
            result['network_calls'] = client.calls
            client.close()
    if any(item['status'] == 'PENDING' for item in reports.values()):
        now = datetime.fromisoformat(result['ts'])
        overdue = any(item['status'] == 'PENDING' and
                      now - datetime.fromisoformat(first_pending_at[kind]) >= timedelta(hours=20)
                      for kind, item in reports.items())
        return 'PENDING', overdue
    return 'COMPLETE', False


def notify_once(folder, today, result):
    """Reserve the daily attempt under run_lock, including failed sends."""
    import requests

    try:
        category = 'pending' if result['status'] == 'PENDING' else 'stopped'
        stamp = folder / f'last_{category}_notice.json'
        if stamp.exists() and json.loads(stamp.read_text()) == today.isoformat():
            return
        write_state(stamp, today.isoformat())
        url = settings.webhook_url()
        affected = ', '.join(k for k, v in result['reports'].items()
                             if v['status'] in {STOPPED, 'PENDING'})
        content = f"FBA週次 {result['week']} {result['status']} {affected}"
        requests.post(url, json={'content': content}, timeout=10, allow_redirects=False)
    except Exception:
        pass


def log_result(root, result):
    folder = root / 'logs'
    folder.mkdir(exist_ok=True)
    with (folder / 'finance_weekly.jsonl').open('a', encoding='utf-8') as log:
        log.write(json.dumps(result, ensure_ascii=False) + '\n')


def run(root, start, max_calls, live, now):
    plans = plans_for(start)
    week = start.isoformat()
    result = {'ts': now.isoformat(), 'week': week, 'network_calls': 0,
              'max_calls': max_calls, 'error': None}
    if not live:
        return {**result, 'status': 'DRY_RUN', 'db_writes': 0, 'plans': plans}

    from .client import run_lock

    result['reports'] = {k: entry('UNKNOWN') for k in KINDS}
    db_path = settings.db_path(root)
    db_path.parent.mkdir(exist_ok=True)
    folder = db_path.parent / 'finance_weekly'
    path = folder / week / 'state.json'
    with ExitStack() as lock:
        try:
            lock.enter_context(run_lock(db_path))
        except BlockingIOError:
            result['status'] = 'SKIPPED_LOCKED'
            log_result(root, result)
            return result
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            result['status'], pending_due = collect(root, plans, path, result)
        except Exception as exc:
            result.update(status=STOPPED, error=error_kind(exc))
        log_result(root, result)
        if (result['status'] in {STOPPED, 'BLOCKED_REVIEW_REQUIRED'}
                or (result['status'] == 'PENDING' and pending_due)):
            notify_once(folder, now.date(), result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--week', metavar='YYYY-MM-DD')
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--max-calls', type=int, default=40)
    args = parser.parse_args(argv)
    now = datetime.now(JST)
    if not 1 <= args.max_calls <= 100:
        parser.error('--max-calls must be between 1 and 100')
    try:
        start = week_start(args.week, now.date())
    except ValueError as exc:
        parser.error(str(exc))
    result = run(ROOT, start, args.max_calls, args.live, now)
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result['status'] in {STOPPED, 'BLOCKED_REVIEW_REQUIRED'} else 0


if __name__ == '__main__':
    raise SystemExit(main())
