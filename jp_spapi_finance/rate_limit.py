"""Per-operation request pacing persisted in SQLite.

Each attempt is reserved before it is sent, so a crash never loses the count,
and a file lock serializes processes using the same database.
"""
import fcntl
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# operation: (min interval seconds, window seconds, max requests per window)
BUDGETS = {
    'amazon_finances': (2.0, 60.0, 20),
    'amazon_reports_list': (60.0, 60.0, 1),
    'amazon_reports_create': (60.0, 60.0, 1),
    'amazon_reports_get': (2.0, 60.0, 20),
    'amazon_reports_document': (60.0, 60.0, 1),
    'amazon_finance_auth': (60.0, 60.0, 1),
    'amazon_finance_download': (60.0, 60.0, 1),
}
SCHEMA = '''CREATE TABLE IF NOT EXISTS communication_budgets (
 operation TEXT PRIMARY KEY, min_interval_seconds REAL NOT NULL, window_seconds REAL NOT NULL,
 max_requests_per_window INTEGER NOT NULL, last_request_at TEXT,
 requests_in_window INTEGER NOT NULL DEFAULT 0, window_started_at TEXT)'''


def parse(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def iso(value):
    return value.astimezone(timezone.utc).isoformat()


def wait_seconds(budget, now):
    last = parse(budget['last_request_at']) if budget.get('last_request_at') else None
    started = parse(budget['window_started_at']) if budget.get('window_started_at') else now
    waits = []
    if last:
        waits.append(max(0, (last + timedelta(seconds=budget['min_interval_seconds']) - now).total_seconds()))
    if budget.get('requests_in_window', 0) >= budget['max_requests_per_window']:
        waits.append(max(0, (started + timedelta(seconds=budget['window_seconds']) - now).total_seconds()))
    return max(waits, default=0)


def reserve_or_wait(db, operation, now, min_interval):
    with db:
        db.execute('BEGIN IMMEDIATE')
        budget = dict(db.execute('SELECT * FROM communication_budgets WHERE operation=?',
                                 (operation,)).fetchone())
        budget['min_interval_seconds'] = max(budget['min_interval_seconds'], min_interval)
        if not budget['window_started_at'] or now >= parse(budget['window_started_at']) + timedelta(
                seconds=budget['window_seconds']):
            budget['window_started_at'] = iso(now)
            budget['requests_in_window'] = 0
        wait = wait_seconds(budget, now)
        if wait == 0:
            db.execute('UPDATE communication_budgets SET last_request_at=?, window_started_at=?, '
                       'requests_in_window=? WHERE operation=?',
                       (iso(now), budget['window_started_at'], budget['requests_in_window'] + 1, operation))
        return wait


def _connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def request_slot(operation, *, min_interval=0, db_path):
    if operation not in BUDGETS:
        raise ValueError('Unknown operation')
    path = Path(db_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (path.parent / f'{operation}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        while True:
            with closing(_connect(path)) as db:
                with db:
                    db.execute(SCHEMA)
                    db.execute('INSERT OR IGNORE INTO communication_budgets '
                               '(operation,min_interval_seconds,window_seconds,max_requests_per_window) '
                               'VALUES(?,?,?,?)', (operation, *BUDGETS[operation]))
                wait = reserve_or_wait(db, operation, datetime.now(timezone.utc), min_interval)
            if wait == 0:
                break
            time.sleep(wait)
        yield
