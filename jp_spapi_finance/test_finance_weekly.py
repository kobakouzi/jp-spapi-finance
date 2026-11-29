"""Exercise the weekly CLI with a real Client, temporary SQLite and offline HTTP."""
from collections import Counter
from contextlib import ExitStack, closing, nullcontext, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

from . import client, finance_weekly as weekly
from .core import REPORTS, TARGET, report_plan


class FakeAmazon:
    secret = 'PRIVATE_FIXTURE_TOKEN'

    def __init__(self):
        self.bodies = {}
        self.status = {}
        self.calls = Counter()
        self.deny = None
        self.report_id = None
        self.content = b'asin\tsku\nASIN1\tSKU1\nASIN2\tSKU2\n'

    def reply(self, data=None, code=200, content=b''):
        return SimpleNamespace(status_code=code, headers={}, json=lambda: data, content=content)

    def post(self, url, **kwargs):
        self.calls['auth'] += 1
        return self.reply({'access_token': self.secret})

    def request(self, method, url, **kwargs):
        if method == 'POST':
            self.calls['create'] += 1
            if self.deny == 'create':
                return self.reply(code=403)
            body = kwargs['json']
            report_id = self.report_id if self.report_id is not None else 'r-' + str(self.calls['create'])
            self.bodies[report_id] = body
            return self.reply({'reportId': report_id})
        if '/documents/' in url:
            self.calls['document'] += 1
            return self.reply({'url': 'https://fixture.amazonaws.com/doc?' + self.secret})
        self.calls['poll'] += 1
        if self.deny == 'poll':
            return self.reply(code=403)
        report_id = unquote(url.rsplit('/', 1)[1])
        body = self.bodies[report_id]
        return self.reply({**body, 'reportId': report_id, 'reportDocumentId': 'doc-' + report_id,
                           'processingStatus': self.status.get(body['reportType'], 'IN_QUEUE')})

    def get(self, url, **kwargs):
        self.calls['download'] += 1
        return self.reply(content=self.content)

    def close(self):
        pass


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.callback(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.monday = date(2026, 11, 16)
        self.clock = datetime(2026, 11, 23, 10, tzinfo=weekly.JST)
        self.folder = self.root / '.spapi_finance/finance_weekly'
        self.path = self.folder / str(self.monday) / 'state.json'
        self.db_path = self.root / '.spapi_finance/finance.sqlite3'
        self.log = self.root / 'logs/finance_weekly.jsonl'
        self.http = FakeAmazon()
        self.config = Mock(return_value={'SP_API_REFRESH_TOKEN': self.http.secret,
                                         'LWA_CLIENT_ID': 'fake-id', 'LWA_CLIENT_SECRET': 'fake-key'})
        stack.enter_context(patch('jp_spapi_finance.config.load_credentials', self.config))
        stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('No sockets')))
        stack.enter_context(patch.object(socket.socket, 'connect_ex', side_effect=AssertionError('No sockets')))
        stack.enter_context(patch.object(client.requests, 'Session', return_value=self.http))
        stack.enter_context(patch.object(client, 'request_slot', side_effect=lambda *a, **kw: nullcontext()))
        stack.enter_context(patch.object(client, 'now', side_effect=lambda: self.clock.isoformat()))
        self.notice = stack.enter_context(patch.object(client.requests, 'post'))
        stack.enter_context(patch.object(Path, 'home', return_value=self.root))
        webhook = self.root / '.config/jp-spapi-finance/webhook_url'
        webhook.parent.mkdir(parents=True)
        webhook.write_text('https://fixture.invalid/' + self.http.secret)
        stack.enter_context(patch.object(weekly, 'ROOT', self.root))
        clock = stack.enter_context(patch.object(weekly, 'datetime', wraps=datetime))
        clock.now.side_effect = lambda tz: self.clock.astimezone(tz)

    def invoke(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = weekly.main(list(args))
        return code, json.loads(out.getvalue())

    def advance(self, **delta):
        self.clock += timedelta(**delta)

    def all_status(self, status):
        self.http.status = {REPORTS[k]: status for k in weekly.KINDS}

    def test_dry_run(self):
        code, result = self.invoke()
        self.assertEqual((code, result['week'], result['network_calls'], result['db_writes']),
                         (0, '2026-11-16', 0, 0))
        self.assertEqual(set(result['plans']), set(weekly.KINDS))
        self.assertFalse(self.db_path.parent.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse(self.http.calls)
        self.config.assert_not_called()
        self.notice.assert_not_called()

    def test_pending_imported_then_complete_week_has_no_calls(self):
        code, first = self.invoke('--live')
        self.assertEqual((code, first['status'], first['network_calls']), (0, 'PENDING', 11))
        self.assertEqual(first['reports'], {k: weekly.entry('PENDING') for k in weekly.KINDS})
        self.assertEqual(self.http.calls['create'], 5)
        self.assertNotIn('reportOptions', self.http.bodies['r-5'])
        self.advance(minutes=30)
        self.all_status('DONE')
        code, second = self.invoke('--live', '--week', str(self.monday))
        self.assertEqual((code, second['status'], second['network_calls']), (0, 'COMPLETE', 16))
        self.assertEqual(second['reports'], {k: weekly.entry('IMPORTED', 2) for k in weekly.KINDS})
        self.assertEqual(self.http.calls['create'], 5)
        before = self.http.calls.copy()
        self.advance(days=1)
        code, third = self.invoke('--live')
        self.assertEqual((code, third['reports'], third['network_calls']), (0, second['reports'], 0))
        self.assertEqual(self.http.calls, before)
        self.assertEqual(self.config.call_count, 2)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM amazon_finance_requests "
                                        "WHERE operation='amazon_reports_create'").fetchone(), (5,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM amazon_finance_report_rows').fetchone(), (10,))
            self.assertEqual(db.execute('SELECT COUNT(*), SUM(row_count) FROM amazon_finance_imports').fetchone(), (5, 10))
        self.assertEqual([json.loads(line) for line in self.log.read_text().splitlines()], [first, second, third])
        for value in ('https://', 'amazonaws.com', self.http.secret, 'fake-key'):
            self.assertNotIn(value, self.log.read_text())

    def test_mixed_progress_and_reused_row_count(self):
        self.all_status('CANCELLED')
        self.http.status[REPORTS['ledger']] = 'IN_PROGRESS'
        code, result = self.invoke('--live')
        self.assertEqual(code, 0)
        for kind in weekly.KINDS[:-1]:
            self.assertEqual(result['reports'][kind], weekly.entry('NO_DATA', 0))
        # Another finance run imported this report between the two weekly runs.
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO amazon_finance_imports VALUES ('r-5', 'hash', 'time', 3)")
        self.advance(minutes=30)
        code, result = self.invoke('--live')
        self.assertEqual((code, result['network_calls'], result['reports']['ledger']),
                         (0, 0, weekly.entry('IMPORTED_REUSED', 3)))
        self.assertEqual(self.http.calls['poll'], 5)

    def test_header_only_done_imports_zero_rows(self):
        self.all_status('DONE')
        self.http.content = b'asin\tsku\n'
        code, result = self.invoke('--live')
        self.assertEqual((code, result['status']), (0, 'COMPLETE'))
        self.assertEqual(result['reports'], {k: weekly.entry('IMPORTED', 0) for k in weekly.KINDS})
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM amazon_finance_imports WHERE row_count=0').fetchone(), (5,))
        self.notice.assert_not_called()

    def test_missing_pending_create_checkpoint_stops_without_recreation(self):
        self.invoke('--live')
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DELETE FROM amazon_finance_requests WHERE operation='amazon_reports_create'")
        self.advance(minutes=30)
        code, result = self.invoke('--live')
        self.assertEqual((code, result['status'], result['network_calls']), (2, weekly.STOPPED, 0))
        self.assertEqual(self.http.calls['create'], 5)

    def test_daily_pending_notice_is_shared_across_weeks(self):
        self.invoke('--live')
        self.invoke('--live', '--week', '2026-11-09')
        self.assertEqual(self.notice.call_count, 0)
        self.advance(minutes=30)
        self.invoke('--live')
        self.assertEqual(self.notice.call_count, 0)
        state = json.loads(self.path.read_text())
        self.assertEqual(state['first_pending_at'],
                         {k: '2026-11-23T10:00:00+09:00' for k in weekly.KINDS})
        self.advance(hours=19, minutes=29)
        self.invoke('--live')
        self.assertEqual(self.notice.call_count, 0)
        self.advance(minutes=1)
        self.invoke('--live')
        self.assertEqual(self.notice.call_count, 1)
        self.assertEqual(json.loads(self.path.read_text())['first_pending_at'], state['first_pending_at'])
        self.advance(hours=4)
        self.invoke('--live')  # Tuesday 10:00, still pending.
        self.invoke('--live', '--week', '2026-11-09')
        self.assertEqual(self.notice.call_count, 1)
        self.advance(days=1)
        self.invoke('--live')
        self.assertEqual(self.notice.call_count, 2)

    def test_pending_notice_does_not_suppress_stop_notice(self):
        self.invoke('--live')
        self.advance(days=1)
        self.invoke('--live')
        self.assertEqual(self.notice.call_count, 1)
        self.advance(minutes=30)
        self.http.deny = 'poll'
        code, result = self.invoke('--live')
        self.assertEqual((code, result['status']), (2, weekly.STOPPED))
        self.assertEqual(self.notice.call_count, 2)
        self.invoke('--live')
        self.assertEqual(self.notice.call_count, 2)

    def test_first_state_write_failure_blocks_next_run_without_calls(self):
        original = weekly.write_state
        failed = False

        def fail_once(path, data):
            nonlocal failed
            if path == self.path and not failed:
                failed = True
                raise OSError('synthetic state write failure')
            return original(path, data)

        with patch.object(weekly, 'write_state', side_effect=fail_once):
            code, result = self.invoke('--live')
            self.assertEqual((code, result['status'], result['network_calls']), (2, weekly.STOPPED, 0))
            self.assertFalse(self.path.exists())
            self.assertTrue(self.path.with_name('STOPPED').is_file())
            self.advance(minutes=30)
            code, result = self.invoke('--live')
        self.assertEqual((code, result['status'], result['network_calls']),
                         (2, 'BLOCKED_REVIEW_REQUIRED', 0))
        self.assertFalse(self.http.calls)
        self.config.assert_not_called()
        self.path.with_name('REVIEWED').touch()
        code, result = self.invoke('--live')
        self.assertEqual((code, result['status']), (0, 'PENDING'))
        self.assertFalse(self.path.with_name('STOPPED').exists())
        self.assertFalse(self.path.with_name('REVIEWED').exists())

    def test_invalid_report_ids_stop_without_leaking_into_weekly_files(self):
        for value in ('https://fixture.invalid/report?token=' + self.http.secret,
                      'Bearer ' + self.http.secret, 'x' * 129, ''):
            with self.subTest(report_id=value):
                self.http.report_id = value
                code, result = self.invoke('--live')
                self.assertEqual((code, result['status'], result['error']),
                                 (2, weekly.STOPPED, 'ValueError'))
                state = json.loads(self.path.read_text())
                self.assertEqual(state['pending_ids'], {})
                self.assertEqual(state['reports']['returns'], weekly.entry(weekly.STOPPED))
                for path in (self.path, self.log):
                    self.assertNotIn(self.http.secret, path.read_text())
                    self.assertNotIn('https://', path.read_text())
                    if value:
                        self.assertNotIn(value, path.read_text())
                before = self.http.calls.copy()
                self.assertEqual(self.invoke('--live')[1]['status'], 'BLOCKED_REVIEW_REQUIRED')
                self.assertEqual(self.http.calls, before)
                # Each malformed response uses an independent week/checkpoint.
                self.monday -= timedelta(weeks=1)
                self.path = self.folder / str(self.monday) / 'state.json'
                self.clock -= timedelta(weeks=1)

    def test_report_id_format_boundaries(self):
        for value in ('a', 'A0._-', 'a' * 128):
            self.assertTrue(weekly.valid_report_id(value))
        for value in (None, 123, '', 'a' * 129, 'a/b', 'a\n', '日本語'):
            self.assertFalse(weekly.valid_report_id(value))

    def test_403_stops_then_blocks_even_in_another_poll_bucket(self):
        self.http.deny = 'poll'
        code, stopped = self.invoke('--live')
        self.assertEqual((code, stopped['status'], stopped['error'], stopped['network_calls']),
                         (2, weekly.STOPPED, 'HTTP_403_amazon_reports_get', 3))
        self.assertEqual(stopped['reports']['returns']['status'], weekly.STOPPED)
        before = self.http.calls.copy()
        self.advance(minutes=30)
        code, blocked = self.invoke('--live')
        self.assertEqual((code, blocked['status'], blocked['network_calls']), (2, 'BLOCKED_REVIEW_REQUIRED', 0))
        self.assertEqual(self.http.calls, before)
        self.assertEqual(self.config.call_count, 1)
        self.assertEqual(self.notice.call_count, 1)
        self.advance(days=1)
        self.notice.side_effect = OSError('https://fixture.invalid/' + self.http.secret)
        self.assertEqual(self.invoke('--live')[1]['status'], 'BLOCKED_REVIEW_REQUIRED')
        self.assertEqual(self.notice.call_count, 2)
        self.assertNotIn(self.http.secret, self.log.read_text())
        self.assertNotIn('https://', self.log.read_text())

    def test_review_is_consumed_and_failed_create_cannot_be_replayed(self):
        self.http.deny = 'create'
        self.invoke('--live')
        marker = self.path.with_name('REVIEWED')
        marker.touch()
        self.advance(minutes=30)
        code, result = self.invoke('--live')
        self.assertEqual((code, result['error'], result['network_calls']), (2, 'REVIEW_REQUIRED_PRIOR_FAILED', 0))
        self.assertFalse(marker.exists())
        self.assertEqual(self.invoke('--live')[1]['status'], 'BLOCKED_REVIEW_REQUIRED')
        self.assertEqual(self.http.calls['create'], 1)

    def test_fatal_and_call_cap_stop(self):
        self.all_status('FATAL')
        code, result = self.invoke('--live')
        self.assertEqual((code, result['error'], self.http.calls['create']), (2, 'FATAL', 1))
        code, result = self.invoke('--week', '2026-11-09', '--live', '--max-calls', '1')
        self.assertEqual((code, result['error'], result['network_calls']), (2, 'LOCAL_CALL_CAP_REACHED', 1))

    def test_interruption_blocks_before_another_request(self):
        with patch.object(self.http, 'request', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke('--live')
        self.advance(minutes=30)
        code, result = self.invoke('--live')
        self.assertEqual((code, result['status'], result['network_calls']), (2, 'BLOCKED_REVIEW_REQUIRED', 0))

    def test_lock_contention(self):
        self.db_path.parent.mkdir()
        with client.run_lock(self.db_path):
            code, result = self.invoke('--live')
        self.assertEqual((code, result['status'], result['network_calls']), (0, 'SKIPPED_LOCKED', 0))
        self.assertFalse(self.db_path.exists())
        self.config.assert_not_called()
        self.notice.assert_not_called()

    def test_dates_and_ledger_scope(self):
        self.clock = datetime(2026, 11, 22, 14, 59, tzinfo=timezone.utc)
        self.assertEqual(self.invoke()[1]['week'], '2026-11-09')
        self.advance(minutes=1)
        plan = self.invoke()[1]['plans']['ledger']
        self.assertEqual(plan['body']['dataStartTime'], '2026-11-15T15:00:00+00:00')
        self.assertEqual(plan['body']['dataEndTime'], '2026-11-22T15:00:00+00:00')
        old = report_plan('ledger', plan['body']['dataStartTime'], plan['body']['dataEndTime'])
        self.assertEqual(old['body']['reportOptions'], {'ASIN': TARGET['asin']})
        self.assertNotIn('reportOptions', plan['body'])
        today = date(2026, 11, 29)
        self.assertEqual(weekly.week_start('2026-08-31', today), date(2026, 8, 31))
        for invalid in ('2026-08-24', '2026-11-23', '2026-11-30', '2026-11-17', '20261116'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                weekly.week_start(invalid, today)
