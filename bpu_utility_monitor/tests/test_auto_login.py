"""Automatic sign-in: only with saved details, never past a code, never a third try after a refusal."""
import datetime as dt
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import addon


class FakeFlow:
    def __init__(self, results, verify='authorized'):
        self.results, self.verify_result = list(results), verify
        self.logins, self.verifies, self.started = [], [], 0

    def close(self): pass
    def texted(self): return False

    def login(self, email, password):
        self.logins.append((email, password))
        out = self.results.pop(0)
        if isinstance(out, Exception): raise out
        return out

    def verify(self, code, remember=False):
        self.verifies.append((code, remember))
        return self.verify_result


class AutoLoginTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); root = Path(self.temp.name)
        self.store = root/'store'; self.secret = root/'secret'
        for p in (self.store, self.secret): p.mkdir()
        self.auth = self.secret/'bpu-session.json'; self.auth.write_text('{}')
        self.ctrl = addon.Controller(dict(addon.DEFAULTS), self.store, self.store, self.auth, threading.Event())
        self.notes = []
        patcher = mock.patch.object(addon, 'notify_ha', side_effect=self.notes.append); patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self): self.temp.cleanup()

    def sync(self, outcomes, flow):
        self.ctrl.flow = flow
        with mock.patch.object(addon, 'sync_once', side_effect=outcomes) as s:
            self.ctrl._do_sync()
        return s

    def run_action(self, action, payload, flow):
        """Drive the real worker loop for one queued action."""
        self.ctrl.flow = flow; self.ctrl.next_sync = float('inf'); self.ctrl.stop.clear()
        t = threading.Thread(target=self.ctrl.run); t.start()
        self.assertTrue(self.ctrl.submit(action, payload))
        for _ in range(100):
            if not self.ctrl.snapshot()['busy']: break
            threading.Event().wait(.02)
        with self.ctrl.lock: self.ctrl.opts['automatic_sync'] = False
        self.ctrl.stop.set(); t.join(5)

    def test_expired_session_signs_in_again_and_finishes_the_sync(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        flow = FakeFlow(['authorized'])
        s = self.sync(['login_required', 'ok'], flow)
        self.assertEqual((flow.logins, s.call_count, self.ctrl.phase), ([('a@b.c', 'pw')], 2, 'authorized'))
        self.assertLess(self.ctrl.next_sync, float('inf'))
        self.assertEqual(self.notes, [None])          # only clears an older message

    def test_without_saved_details_nothing_is_tried(self):
        flow = FakeFlow([])
        self.sync(['login_required'], flow)
        self.assertEqual((flow.logins, self.ctrl.phase, self.ctrl.next_sync), ([], 'login_required', float('inf')))

    def test_code_request_pauses_and_notifies_once(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        flow = FakeFlow(['mfa_required'])
        self.sync(['login_required'], flow)
        self.assertEqual((self.ctrl.phase, self.ctrl.saved.paused, len(self.notes)), ('mfa_required', 'code', 1))
        self.sync(['login_required'], flow)          # e.g. after a restart: no second text message
        self.assertEqual(len(flow.logins), 1)

    def test_refused_password_is_tried_once_more_and_never_a_third_time(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        flow = FakeFlow(['login_failed'] * 2)
        self.sync(['login_required'], flow)
        self.assertEqual((self.ctrl.saved.paused, self.notes), ('', []))
        self.assertAlmostEqual(self.ctrl.next_sync - time.monotonic(), 3600, delta=5)
        for _ in range(3): self.sync(['login_required'], flow)
        self.assertEqual((len(flow.logins), self.ctrl.saved.paused, self.ctrl.next_sync, len(self.notes)), (2, 'password', float('inf'), 1))

    def test_a_single_refusal_is_forgotten_after_a_good_sign_in(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        flow = FakeFlow(['login_failed', 'authorized', 'login_failed', 'authorized'])
        for answers in (['login_required'], ['login_required', 'ok']) * 2: self.sync(answers, flow)
        self.assertEqual((self.ctrl.saved.paused, self.ctrl.phase), ('', 'authorized'))

    def test_an_outage_never_ends_automatic_sign_in(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        flow = FakeFlow([OSError()] * 30 + ['authorized'])
        waits = []
        for _ in range(30):
            self.sync(['login_required'], flow); waits.append(round((self.ctrl.next_sync - time.monotonic()) / 60))
        self.assertEqual((waits[:4], set(waits[4:]), self.ctrl.saved.paused), ([10, 30, 60, 60], {60}, ''))
        self.assertEqual(len(self.notes), 1)          # one message for the whole outage
        self.sync(['login_required', 'ok'], flow)
        self.assertEqual((self.ctrl.phase, self.notes[-1]), ('authorized', None))

    def test_after_the_password_was_sent_the_next_try_waits_an_hour(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        self.sync(['login_required'], FakeFlow([addon.SignInUnclear()]))
        self.assertAlmostEqual(self.ctrl.next_sync - time.monotonic(), 3600, delta=5)

    def test_a_week_of_sessions_that_end_every_eight_hours(self):
        """With the code turned off at BPU: nothing to do by hand, and no sync that fails."""
        self.ctrl.saved.save('a@b.c', 'pw')
        flow, left, done = FakeFlow(['authorized'] * 30), [0], []

        def portal(*_a):
            if left[0] <= 0: left[0] = 8; return 'login_required'
            left[0] -= 1; done.append(1); return 'ok'
        self.ctrl.flow = flow
        with mock.patch.object(addon, 'sync_once', side_effect=portal):
            for _ in range(24 * 7): self.ctrl._do_sync(); self.assertEqual(self.ctrl.phase, 'authorized')
        self.assertEqual((len(done), len(flow.logins)), (168, 21))

    def test_a_lost_session_file_is_no_problem_with_a_saved_sign_in(self):
        self.ctrl.saved.save('a@b.c', 'pw'); self.auth.unlink()
        fresh = addon.Controller(dict(addon.DEFAULTS), self.store, self.store, self.auth, threading.Event())
        self.assertLess(fresh.next_sync, float('inf'))
        fresh.saved.pause('code')
        again = addon.Controller(dict(addon.DEFAULTS), self.store, self.store, self.auth, threading.Event())
        self.assertEqual(again.next_sync, float('inf'))

    def test_try_again_after_the_code_was_turned_off(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        self.sync(['login_required'], FakeFlow(['mfa_required']))
        self.assertFalse(self.ctrl.submit('retry'))       # the code page is still open
        self.ctrl.phase = 'login_required'
        self.assertIn('Try automatic sign-in again', addon.view(self.ctrl, True, 'x'))
        flow = FakeFlow(['authorized'])
        with mock.patch.object(addon, 'sync_once', side_effect=['login_required', 'ok', 'ok', 'ok']):
            self.run_action('retry', (), flow)
        self.assertEqual((flow.logins, self.ctrl.saved.paused, self.ctrl.phase), ([('a@b.c', 'pw')], '', 'authorized'))

    def test_a_crash_during_a_scheduled_sync_does_not_end_the_schedule(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        with mock.patch.object(addon, 'sync_once', side_effect=KeyError('odd')):
            self.run_action('sync', (), FakeFlow([]))
        self.assertAlmostEqual(self.ctrl.next_sync - time.monotonic(), 3600, delta=10)

    def test_the_box_is_ticked_and_the_way_to_stop_codes_is_explained(self):
        self.ctrl.phase = 'login_required'
        page = addon.view(self.ctrl, True, 'x')
        self.assertIn('name="keep" value="yes" checked', page); self.assertIn('Disable Multi-Factor Authentication', page)

    def test_saved_only_after_success_and_only_if_ticked(self):
        self.run_action('login', ('a@b.c', 'pw', True), FakeFlow(['login_failed']))
        self.assertFalse(self.ctrl.saved.present)
        self.run_action('login', ('a@b.c', 'pw', True), FakeFlow(['authorized']))
        self.assertEqual(self.ctrl.saved.usable(), ('a@b.c', 'pw'))
        self.assertEqual(os.stat(self.ctrl.saved.path).st_mode & 0o777, 0o600)
        self.run_action('login', ('a@b.c', 'pw', False), FakeFlow(['authorized']))
        self.assertFalse(self.ctrl.saved.present)

    def test_code_after_manual_login_saves_and_asks_to_remember(self):
        flow = FakeFlow(['mfa_required'])
        self.run_action('login', ('a@b.c', 'pw', True), flow)
        self.assertFalse(self.ctrl.saved.present)
        self.run_action('verify', ('123456',), flow)
        self.assertEqual((flow.verifies, self.ctrl.saved.usable()), ([('123456', True)], ('a@b.c', 'pw')))

    def test_code_after_automatic_login_resumes_it(self):
        self.ctrl.saved.save('a@b.c', 'pw')
        flow = FakeFlow(['mfa_required'])
        self.sync(['login_required'], flow)
        self.run_action('verify', ('123456',), flow)
        self.assertEqual((self.ctrl.saved.paused, self.ctrl.saved.usable()), ('', ('a@b.c', 'pw')))
        self.assertIsNone(self.notes[-1])

    def test_forget_and_clear_delete_the_details(self):
        for action in ('forget', 'clear'):
            self.ctrl.saved.save('a@b.c', 'pw')
            self.run_action(action, (), FakeFlow([]))
            self.assertFalse(self.ctrl.saved.path.exists())

    def test_gap_is_filled_after_days_signed_out(self):
        self.assertEqual(self.ctrl._lookback(), 7)
        ago = lambda d: json.dumps({'last_success': (dt.datetime.now(dt.UTC)-dt.timedelta(days=d)).isoformat()})
        for days, want in ((1, 7), (10, 13), (90, 31)):
            self.ctrl.state_file.write_text(ago(days)); self.assertEqual(self.ctrl._lookback(), want)

    def test_page_shows_state_but_never_the_details(self):
        self.ctrl.saved.save('secret@b.c', 'hunter2pw'); self.ctrl.saved.pause('code'); self.ctrl.phase = 'login_required'
        page = addon.view(self.ctrl, True, 'x')
        self.assertIn('Paused: BPU asked for a code', page); self.assertIn('Forget saved sign-in', page); self.assertIn('Keep me signed in', page)
        self.assertNotIn('hunter2pw', page); self.assertNotIn('secret@b.c', page)


if __name__ == '__main__': unittest.main()
