"""Codes made from the user's own authenticator secret. All secrets here are made up."""
import base64
import http.client
import io
import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import addon
from authenticator import Authenticator, BadSecret, make, parse, read_qr
from test_auto_login import AutoLoginTests as Base, FakeFlow

HERE = Path(__file__).parent
SECRET = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'


class CodeTests(unittest.TestCase):
    def test_the_examples_of_the_standard(self):
        # RFC 6238, appendix B
        for algorithm, size, codes in (('SHA1', 20, ('94287082', '07081804', '14050471', '89005924', '69279037', '65353130')),
                                       ('SHA256', 32, ('46119246', '68084774', '67062674', '91819424', '90698825', '77737706')),
                                       ('SHA512', 64, ('90693936', '25091201', '99943326', '93441116', '38618901', '47863826'))):
            key = base64.b32encode((b'1234567890' * 7)[:size]).decode()
            spec = {'secret': key.rstrip('='), 'digits': 8, 'period': 30, 'algorithm': algorithm}
            self.assertEqual(tuple(make(spec, t) for t in (59, 1111111109, 1111111111, 1234567890, 2000000000, 20000000000)), codes)

    def test_ways_to_write_a_secret(self):
        want = {'secret': SECRET, 'digits': 6, 'period': 30, 'algorithm': 'SHA1'}
        for text in (SECRET, ' jbsw y3dp ehpk 3pxp jbsw y3dp ehpk 3pxp ', 'JBSW-Y3DP-EHPK-3PXP-JBSW-Y3DP-EHPK-3PXP====',
                     f'otpauth://totp/BPU:me?secret={SECRET}&issuer=BPU', f'OTPAUTH://TOTP/x?secret={SECRET.lower()}&algorithm=SHA-1&digits=6&period=30'):
            self.assertEqual(parse(text), want)
        self.assertEqual(parse(f'otpauth://totp/x?secret={SECRET}&digits=8&period=60&algorithm=SHA256')['period'], 60)

    def test_wrong_input_is_explained_and_never_repeated(self):
        for text in ('', '123456', '123 456', 'my password 1890', 'JBSWY3DP', 'JBSWY3DPEHPK3PXPA', f'otpauth://hotp/x?secret={SECRET}', 'otpauth://totp/x', 'otpauth-migration://offline?data=abc',
                     f'otpauth://totp/x?secret={SECRET}&digits=99', f'otpauth://totp/x?secret={SECRET}&period=0', f'otpauth://totp/x?secret={SECRET}&digits=a', f'otpauth://totp/x?secret={SECRET}&algorithm=MD5'):
            with self.assertRaises(BadSecret) as caught: parse(text)
            self.assertNotIn(SECRET, str(caught.exception))
            if len(text) > 6: self.assertNotIn(text, str(caught.exception))


class QrTests(unittest.TestCase):
    def test_the_picture_of_the_code(self):
        self.assertEqual(parse(read_qr((HERE/'qr.png').read_bytes()))['secret'], SECRET)

    def test_a_phone_screenshot(self):
        from PIL import Image
        code = Image.open(HERE/'qr.png').convert('RGB')
        for side, background, kind in ((450, (24, 28, 34), 'JPEG'), (150, 'white', 'PNG'), (450, 'black', 'WEBP')):
            shot = Image.new('RGB', (1179, 2556), background); shot.paste(code.resize((side, side), Image.Resampling.BILINEAR), (360, 900))
            out = io.BytesIO(); shot.save(out, kind, quality=70)
            self.assertEqual(parse(read_qr(out.getvalue()))['secret'], SECRET, (side, kind))

    def test_pictures_that_do_not_help(self):
        from PIL import Image
        empty = io.BytesIO(); Image.new('RGB', (300, 300), 'white').save(empty, 'PNG')
        for data, words in ((empty.getvalue(), 'No QR code'), ((HERE/'qr_other.png').read_bytes(), 'something else'), (b'not a picture', 'can’t be opened'), (b'', 'can’t be opened'),
                            ((HERE/'qr.png').read_bytes()[:200], 'can’t be opened')):
            with self.assertRaises(BadSecret) as caught: read_qr(data)
            self.assertIn(words, str(caught.exception))
        with mock.patch('authenticator.ctypes.CDLL', side_effect=OSError), self.assertRaisesRegex(BadSecret, 'Paste the secret'): read_qr(empty.getvalue())
        with mock.patch('authenticator.MAX_PIXELS', 1000), self.assertRaisesRegex(BadSecret, 'too large'): read_qr(empty.getvalue())


class SignInTests(Base):
    """Everything of automatic sign-in, plus what changes with a secret."""
    def give_secret(self):
        self.ctrl.codes.save(parse(SECRET)); self.ctrl.saved.save('a@b.c', 'pw')
        # No waiting for the clock: every look gives the next code
        clock = [1_800_000_000]
        def show(at=None):
            clock[0] += 30; value = self.ctrl.codes._read()
            return value and (make(value, clock[0]), 30, make(value, clock[0] + 30))
        patcher = mock.patch.object(self.ctrl.codes, 'show', show); patcher.start(); self.addCleanup(patcher.stop)

    def test_the_app_answers_the_code_itself(self):
        self.give_secret(); flow = FakeFlow(['mfa_required'])
        s = self.sync(['login_required', 'ok'], flow)
        self.assertEqual((s.call_count, self.ctrl.phase, self.ctrl.saved.paused, self.ctrl.codes.works), (2, 'authorized', '', True))
        self.assertEqual(len(flow.verifies), 1); self.assertRegex(flow.verifies[0][0], r'^\d{6}$'); self.assertTrue(flow.verifies[0][1])

    def test_a_week_with_the_code_on(self):
        self.give_secret(); flow, left, done = FakeFlow(['mfa_required'] * 30), [0], []
        def portal(*_a):
            if left[0] <= 0: left[0] = 8; return 'login_required'
            left[0] -= 1; done.append(1); return 'ok'
        self.ctrl.flow = flow
        with mock.patch.object(addon, 'sync_once', side_effect=portal):
            for _ in range(24 * 7): self.ctrl._do_sync(); self.assertEqual(self.ctrl.phase, 'authorized')
        self.assertEqual((len(done), len(flow.logins), len(flow.verifies), [n for n in self.notes if n]), (168, 21, 21, []))

    def test_a_refused_code_is_tried_twice_and_then_it_stops(self):
        self.give_secret(); flow = FakeFlow(['mfa_required'] * 5, verify='mfa_required')
        self.sync(['login_required'], flow)
        codes = [c for c, _ in flow.verifies]
        self.assertEqual((len(codes), len(set(codes)), self.ctrl.saved.paused, self.ctrl.phase, len(self.notes)), (2, 2, 'code', 'mfa_required', 1))
        for _ in range(3): self.sync(['login_required'], flow)
        self.assertEqual((len(flow.logins), len(flow.verifies)), (1, 2))      # nothing more until the user acts
        self.ctrl.phase = 'mfa_required'                                      # the page is still open: a code typed by hand works
        self.run_action('verify', ('123456',), FakeFlow([]))
        self.assertEqual((self.ctrl.phase in ('authorized', 'error', 'syncing'), self.ctrl.saved.paused), (True, ''))

    def test_a_texted_code_is_tried_once_only(self):
        self.give_secret(); flow = FakeFlow(['mfa_required'], verify='mfa_required'); flow.texted = lambda: True
        self.sync(['login_required'], flow)
        self.assertEqual((len(flow.verifies), self.ctrl.saved.paused), (1, 'code')); self.assertIn('text message', self.notes[0])

    def test_thrown_back_to_the_start_is_not_called_a_wrong_password(self):
        self.give_secret(); flow = FakeFlow(['mfa_required'], verify='login_failed')
        self.sync(['login_required'], flow)
        self.assertEqual((len(flow.verifies), self.ctrl.saved.paused, self.ctrl.phase), (1, 'code', 'login_required'))

    def test_an_outage_on_the_code_page_is_tried_again_later(self):
        self.give_secret(); flow = FakeFlow(['mfa_required'])
        def broken(*_a, **_k): raise OSError('secret text')
        flow.verify = broken; self.sync(['login_required'], flow)
        self.assertEqual((self.ctrl.saved.paused, self.notes), ('', [])); self.assertAlmostEqual(self.ctrl.next_sync - time.monotonic(), 3600, delta=5)

    def test_signing_in_by_hand_needs_no_code_either(self):
        self.give_secret(); self.ctrl.saved.forget(); flow = FakeFlow(['mfa_required'])
        self.run_action('login', ('new@b.c', 'pw2', True), flow)
        self.assertEqual((len(flow.verifies), self.ctrl.saved.usable()), (1, ('new@b.c', 'pw2')))

    def test_adding_it_while_the_app_waits_for_a_code(self):
        self.ctrl.saved.save('a@b.c', 'pw'); self.sync(['login_required'], FakeFlow(['mfa_required']))
        self.run_action('authenticator', (parse(SECRET),), FakeFlow([]))
        self.assertEqual((self.ctrl.phase, self.ctrl.codes.present, self.ctrl.codes.works), ('login_required', True, False))
        self.assertIn('Try automatic sign-in again', addon.view(self.ctrl, True, 'x'))

    def test_the_file_is_private_and_can_be_deleted(self):
        self.run_action('authenticator', (parse(SECRET),), FakeFlow([]))
        self.assertEqual(os.stat(self.ctrl.codes.path).st_mode & 0o777, 0o600); self.assertEqual(self.ctrl.codes.path.parent, self.secret)
        self.run_action('forget', (), FakeFlow([])); self.assertTrue(self.ctrl.codes.present)      # the sign-in only
        self.run_action('authenticator_forget', (), FakeFlow([])); self.assertFalse(self.ctrl.codes.path.exists())

    def test_nothing_secret_in_the_log(self):
        self.give_secret()
        with self.assertLogs('bpu.app', 'INFO') as log:
            self.sync(['login_required', 'ok'], FakeFlow(['mfa_required'])); flow = FakeFlow(['mfa_required'], verify='mfa_required'); self.sync(['login_required'], flow)
        text = '\n'.join(log.output); self.assertNotIn(SECRET, text); self.assertNotRegex(text, r'\b\d{6}\b')


class TimingTests(unittest.TestCase):
    def test_no_code_that_runs_out_or_was_used(self):
        import tempfile
        saved = Authenticator(Path(tempfile.mkdtemp())/'a.json'); saved.save(parse(SECRET)); now = [1_800_000_027.0]
        class Stop:
            def is_set(self): return False
            def wait(self, seconds): now[0] += seconds
        with mock.patch('authenticator.time.time', lambda: now[0]):
            first = saved.fresh(None, Stop()); self.assertEqual(int(now[0]) % 30, 0)
            self.assertNotEqual(saved.fresh(first, Stop()), first); self.assertGreaterEqual(now[0], 1_800_000_060)
        saved.path.write_text('broken'); self.assertFalse(saved.present); self.assertIsNone(saved.fresh(None, Stop()))


class PageTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory(); root = Path(self.temp.name); (root/'secret').mkdir()
        self.stop = threading.Event(); self.ctrl = addon.Controller({**addon.DEFAULTS, 'automatic_sync': False}, root, root, root/'secret'/'s.json', self.stop)
        self.ctrl.flow = FakeFlow([]); self.worker = threading.Thread(target=self.ctrl.run); self.worker.start()
        self.server = addon.make_server({'controller': self.ctrl, 'mqtt': True, 'csrf': 'good'}, ('127.0.0.1', 0), {'127.0.0.1'})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self): self.server.shutdown(); self.server.server_close(); self.stop.set(); self.worker.join(5); self.temp.cleanup()

    def ask(self, method, path, body=None, kind='application/x-www-form-urlencoded'):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=20); c.request(method, path, body, {'Content-Type': kind} if body else {})
        r = c.getresponse(); text = r.read().decode(); c.close(); return r.status, text

    def form(self, csrf='good', secret='', qr=b''):
        b = b'xyzBoundary'; part = lambda head, data: b'--' + b + b'\r\nContent-Disposition: form-data; ' + head + b'\r\n\r\n' + data + b'\r\n'
        body = part(b'name="csrf"', csrf.encode()) + part(b'name="qr"; filename="a.png"\r\nContent-Type: image/png', qr) + part(b'name="secret"', secret.encode()) + b'--' + b + b'--\r\n'
        out = self.ask('POST', '/authenticator', body, 'multipart/form-data; boundary=xyzBoundary')
        for _ in range(100):
            if not self.ctrl.snapshot()['busy']: break
            time.sleep(.02)
        return out

    def code_on_page(self, page): return addon.re.search(r'class="code">(\d{3}) (\d{3})<', page)

    def test_from_screenshot_to_code(self):
        self.assertIn('Let the app make the codes', self.ask('GET', '/')[1])
        self.assertEqual(self.form(qr=(HERE/'qr.png').read_bytes())[0], 303)
        page = self.ask('GET', '/')[1]; shown = self.code_on_page(page)
        spec = parse(SECRET); self.assertIn(''.join(shown.groups()), {make(spec, time.time()), make(spec, time.time() - 30)}); self.assertNotIn(SECRET, page)
        # once it has worked, the code is there only when asked for
        self.ctrl.codes.confirm(); self.assertIsNone(self.code_on_page(self.ask('GET', '/')[1]))
        self.assertEqual(self.ask('POST', '/code', 'csrf=bad')[0], 403)
        self.assertIsNotNone(self.code_on_page(self.ask('POST', '/code', 'csrf=good')[1]))
        self.assertEqual(self.ask('POST', '/authenticator_forget', 'csrf=good')[0], 303)

    def test_pasted_secret_and_mistakes(self):
        self.assertEqual(self.form(csrf='bad', secret=SECRET)[0], 403); self.assertFalse(self.ctrl.codes.present)
        for given in ({}, {'secret': '123456'}, {'qr': (HERE/'qr_other.png').read_bytes()}):
            status, page = self.form(**given); self.assertEqual(status, 400); self.assertIn('role="status"', page); self.assertFalse(self.ctrl.codes.present)
        self.assertEqual(self.form(secret=SECRET.lower())[0], 303); self.assertTrue(self.ctrl.codes.present)

    def test_other_requests_keep_their_small_limit(self):
        self.assertEqual(self.ask('POST', '/login', 'csrf=good&email=a@b.c&password=' + 'x' * 9000)[0], 400)


del Base
if __name__ == '__main__': unittest.main()
