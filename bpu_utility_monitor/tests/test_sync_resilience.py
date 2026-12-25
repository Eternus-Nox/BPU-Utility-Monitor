import datetime as dt
import unittest
from unittest import mock

import portal_sync
from portal_sync import (LoginRequired, PortalError, is_retryable,
                         login_page_shown, run_services, safe_reason, export_meter)


class TimeoutError(Exception):  # same name Playwright uses
    pass


class Error(Exception):  # Playwright's generic error class name
    pass


class SafeReasonTests(unittest.TestCase):
    def test_keeps_type_and_message(self):
        self.assertEqual(safe_reason(TimeoutError('Timeout 30000ms exceeded.')),
                         'TimeoutError: Timeout 30000ms exceeded.')

    def test_strips_query_strings_and_identifiers(self):
        exc = Error('net::ERR_ABORTED at https://account.jamestownnybpu.gov/api/shared/interval'
                    '?account_number=123456789&meter_id=ABC123\nCall log:\n  - navigating')
        text = safe_reason(exc)
        self.assertNotIn('123456789', text)
        self.assertNotIn('ABC123', text)
        self.assertNotIn('Call log', text)
        self.assertIn('/api/shared/interval', text)

    def test_hides_long_numbers(self):
        self.assertNotIn('9876543210', safe_reason(ValueError('account 9876543210 not found')))

    def test_empty_message(self):
        self.assertEqual(safe_reason(Error()), 'Error')


class RetryableTests(unittest.TestCase):
    def test_timeouts_and_browser_errors_retry(self):
        self.assertTrue(is_retryable(TimeoutError('x')))
        self.assertTrue(is_retryable(Error('x')))

    def test_validation_and_login_do_not_retry(self):
        self.assertFalse(is_retryable(PortalError('x')))
        self.assertFalse(is_retryable(LoginRequired('x')))
        self.assertFalse(is_retryable(ValueError('x')))


class RunServicesTests(unittest.TestCase):
    def run_with(self, outcomes):
        calls = []
        def attempt(kind, progress):
            calls.append(kind)
            progress['stage'] = 'waiting for the Download my data link'
            result = outcomes[kind].pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        status = {'services': {}}
        ok = run_services(['electricity', 'water'], attempt, status, sleep=lambda s: None)
        return ok, status, calls

    def test_electricity_failure_does_not_block_water(self):
        ok, status, calls = self.run_with({
            'electricity': [PortalError('Export link did not update')],
            'water': [{'rows': 24}],
        })
        self.assertFalse(ok)
        self.assertEqual(calls, ['electricity', 'water'])
        self.assertEqual(status['services']['water']['status'], 'ok')
        self.assertEqual(status['services']['electricity']['status'], 'error')
        self.assertEqual(status['services']['electricity']['stage'], 'waiting for the Download my data link')
        self.assertIn('Export link did not update', status['services']['electricity']['reason'])

    def test_timeout_is_retried_once(self):
        ok, status, calls = self.run_with({
            'electricity': [TimeoutError('Timeout 60000ms exceeded.'), {'rows': 168}],
            'water': [{'rows': 168}],
        })
        self.assertTrue(ok)
        self.assertEqual(calls, ['electricity', 'electricity', 'water'])

    def test_repeated_timeout_gives_up(self):
        ok, status, calls = self.run_with({
            'electricity': [TimeoutError('a'), TimeoutError('b')],
            'water': [{'rows': 1}],
        })
        self.assertFalse(ok)
        self.assertEqual(calls.count('electricity'), portal_sync.ATTEMPTS)
        self.assertEqual(status['services']['water']['status'], 'ok')

    def test_login_required_stops_everything(self):
        with self.assertRaises(LoginRequired):
            self.run_with({'electricity': [LoginRequired('expired')], 'water': [{'rows': 1}]})


class FakeLocator:
    def __init__(self, count=0):
        self._count = count
    def count(self):
        return self._count


class FakePage:
    def __init__(self, url, password_box=False):
        self.url = url
        self.password_box = password_box
    def locator(self, selector):
        return FakeLocator(1 if (self.password_box and 'password' in selector) else 0)


class LoginDetectionTests(unittest.TestCase):
    def test_login_paths(self):
        for path in ('/login', '/mfa-check', '/'):
            self.assertTrue(login_page_shown(FakePage('https://account.jamestownnybpu.gov' + path)))

    def test_customer_page_with_password_box(self):
        self.assertTrue(login_page_shown(FakePage('https://account.jamestownnybpu.gov/customer/home', True)))

    def test_normal_customer_page(self):
        self.assertFalse(login_page_shown(FakePage('https://account.jamestownnybpu.gov/customer/electric-smart-meters')))


class ExportMeterTests(unittest.TestCase):
    def test_redirect_to_sign_in_while_waiting_is_login_required(self):
        page = mock.MagicMock()
        page.url = 'https://account.jamestownnybpu.gov/customer/electric-smart-meters'
        page.goto.return_value = mock.Mock(status=200)
        page.locator.return_value.count.return_value = 0
        heading = mock.MagicMock()
        def redirect(**kwargs):
            page.url = 'https://account.jamestownnybpu.gov/login'
            raise TimeoutError('Timeout 60000ms exceeded.')
        heading.wait_for.side_effect = redirect
        page.get_by_text.return_value.first = heading
        progress = {}
        with self.assertRaises(LoginRequired):
            export_meter(page, mock.MagicMock(), 'water', dt.date(2026, 12, 12), dt.date(2026, 12, 18),
                         progress=progress)
        self.assertEqual(progress['stage'], 'waiting for the Interval Profile section')

    def test_export_button_names(self):
        for name in ('Export', ' export ', 'Download my data'):
            self.assertTrue(portal_sync.EXPORT_NAME.match(name))
        for name in ('Export all', 'Exported'):
            self.assertFalse(portal_sync.EXPORT_NAME.match(name))


if __name__ == '__main__':
    unittest.main()


class ChartDataTests(unittest.TestCase):
    def test_amcharts_records(self):
        from portal_sync import rows_from_records
        records = [{'date': {'date': '2026-12-17T01:00:00'}, 'consumption': '2.35', 'temperature': 30, 'color': '#e84c3d'},
                   {'date': {'date': '2026-12-17T02:00:00'}, 'consumption': 1.5, 'temperature': None}]
        rows = rows_from_records(records, '100000001-KWH', 'kWh')
        self.assertEqual(rows[0], ('100000001-KWH', '2026-12-17T01:00:00', '2.35', 'kWh', 30.0, '', None, None))
        self.assertIsNone(rows[1][4])

    def test_chart_csv_dates(self):
        from portal_sync import rows_from_records, records_from_csv
        raw = b'"date","consumption","temperature"\n"12/17/2026 1:00 PM",2.5,31\n"12/17/2026 2:00 PM",2.0,\n'
        rows = rows_from_records(records_from_csv(raw), '100000002-CCF', 'CCF')
        self.assertEqual([r[1] for r in rows], ['2026-12-17T13:00:00', '2026-12-17T14:00:00'])

    def test_daily_totals_are_refused(self):
        from portal_sync import rows_from_records
        records = [{'date': {'date': f'2026-12-1{d}T00:00:00'}, 'consumption': 60} for d in range(3, 8)]
        with self.assertRaises(PortalError):
            rows_from_records(records, 'm-KWH', 'kWh')

    def test_unknown_fields_are_named(self):
        from portal_sync import rows_from_records
        with self.assertRaises(PortalError) as ctx:
            rows_from_records([{'x': 1, 'y': 2}], 'm-KWH', 'kWh')
        self.assertIn('x, y', str(ctx.exception))
