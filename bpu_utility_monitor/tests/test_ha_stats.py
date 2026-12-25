import datetime as dt
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import ha_stats
import monitor
import portal_sync
from history import packets


class FakeSocket:
    def __init__(self, accept=True, fail_on=None):
        self.accept, self.fail_on = accept, fail_on
        self.sent, self.closed = [], False
        self.inbox = [json.dumps({"type": "auth_required"})]

    def recv(self):
        return self.inbox.pop(0)

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg["type"] == "auth":
            self.inbox.append(json.dumps({"type": "auth_ok" if self.accept else "auth_invalid"}))
        else:
            ok = self.fail_on is None or self.fail_on not in msg["metadata"]["statistic_id"]
            reply = {"id": msg["id"], "type": "result", "success": ok}
            if not ok:
                reply["error"] = {"message": "nope"}
            self.inbox.append(json.dumps({"type": "event", "id": 999}))  # unrelated traffic
            self.inbox.append(json.dumps(reply))

    def close(self):
        self.closed = True


def sample_rows():
    return [{"stamp": f"2026-12-15T{h:02d}:00:00", "usage": "1.5"} for h in range(0, 4)] + \
           [{"stamp": "2026-12-15T08:00:00", "usage": "2"}]


NOW = dt.datetime(2026, 12, 20, 12, tzinfo=dt.UTC)


class WriterTests(unittest.TestCase):
    def built(self):
        return {"electricity": packets(sample_rows(), "electricity", NOW)}

    def test_message_carries_each_reading_in_its_own_hour(self):
        payload = next(iter(self.built()["electricity"].values()))
        msg = ha_stats.import_message("electricity", payload)
        self.assertEqual(msg["type"], "recorder/import_statistics")
        meta = msg["metadata"]
        self.assertEqual(meta["statistic_id"], "bpu_utilities:electricity")
        self.assertEqual(meta["source"], "bpu_utilities")
        self.assertEqual((meta["unit_of_measurement"], meta["unit_class"], meta["has_sum"], meta["mean_type"]),
                         ("kWh", "energy", True, 0))
        starts = [s["start"] for s in msg["stats"]]
        # 00:00 New York is 05:00 UTC; a zero anchor sits one hour before each run.
        self.assertEqual(starts[0], "2026-12-15T04:00:00+00:00")
        self.assertIn("2026-12-15T13:00:00+00:00", starts)
        self.assertAlmostEqual(msg["stats"][-1]["sum"], 8.0)

    def test_writes_once_then_only_changes(self):
        sock = FakeSocket()
        writer = ha_stats.StatisticsWriter(token="t", connect=lambda url: sock)
        self.assertEqual(writer.write(self.built()), 1)
        self.assertEqual(sock.sent[0], {"type": "auth", "access_token": "t"})
        self.assertTrue(sock.closed)
        sock2 = FakeSocket()
        writer._connect = lambda url: sock2
        self.assertEqual(writer.write(self.built()), 0)
        self.assertEqual(sock2.sent, [])

    def test_no_token_does_nothing(self):
        writer = ha_stats.StatisticsWriter(token="", connect=lambda url: self.fail("connected"))
        self.assertFalse(writer.ready)
        self.assertEqual(writer.write(self.built()), 0)

    def test_refused_token_raises_and_keeps_months_pending(self):
        writer = ha_stats.StatisticsWriter(token="t", connect=lambda url: FakeSocket(accept=False))
        with self.assertRaises(RuntimeError):
            writer.write(self.built())
        self.assertEqual(writer.sent, {})

    def test_rejected_month_is_retried_later(self):
        built = {"electricity": packets(sample_rows(), "electricity", NOW),
                 "water": packets(sample_rows(), "water", NOW)}
        writer = ha_stats.StatisticsWriter(token="t", connect=lambda url: FakeSocket(fail_on="water"))
        with self.assertRaises(RuntimeError):
            writer.write(built)
        self.assertIn("electricity/2026-12", writer.sent)
        self.assertNotIn("water/2026-12", writer.sent)
        writer._connect = lambda url: FakeSocket()
        self.assertEqual(writer.write(built), 1)

    def test_water_is_in_gallons(self):
        payload = next(iter(packets(sample_rows(), "water", NOW).values()))
        msg = ha_stats.import_message("water", payload)
        self.assertEqual((msg["metadata"]["unit_of_measurement"], msg["metadata"]["unit_class"]), ("gal", "volume"))
        self.assertAlmostEqual(msg["stats"][-1]["sum"], 8.0 * 748)


class HistoryPacketsTests(unittest.TestCase):
    def test_builds_every_kind_from_the_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = monitor.connect(Path(tmp) / "bpu.sqlite3")
            built = monitor.history_packets(db)
            self.assertEqual(set(built), {"electricity", "water", "electricity_cost", "water_cost", "water_sewer_cost"})
            db.close()


class FakeContext:
    def __init__(self, cookies, boom=False):
        self.cookies, self.boom = cookies, boom

    def storage_state(self, indexed_db=False):
        if self.boom:
            raise RuntimeError("browser gone")
        return {"cookies": self.cookies, "origins": []}


class SaveSessionTests(unittest.TestCase):
    def test_renewed_cookies_replace_the_saved_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "bpu-session.json"
            auth.write_text(json.dumps({"cookies": [{"name": "s", "value": "old", "domain": "account.jamestownnybpu.gov"}]}))
            ctx = FakeContext([{"name": "s", "value": "new", "domain": "account.jamestownnybpu.gov"}])
            self.assertTrue(portal_sync.save_session(ctx, auth))
            self.assertEqual(json.loads(auth.read_text())["cookies"][0]["value"], "new")
            self.assertEqual(os.stat(auth).st_mode & 0o777, 0o600)

    def test_keeps_the_old_session_when_the_new_one_is_empty_or_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "bpu-session.json"
            auth.write_text('{"cookies":[{"name":"s","value":"old","domain":".jamestownnybpu.gov"}]}')
            self.assertFalse(portal_sync.save_session(FakeContext([{"name": "x", "domain": "example.com"}]), auth))
            self.assertFalse(portal_sync.save_session(FakeContext([], boom=True), auth))
            self.assertIn('"old"', auth.read_text())


if __name__ == "__main__":
    unittest.main()


class SyncSavesSessionTests(unittest.TestCase):
    """sync_once keeps the portal's renewed cookies, except after a sign-in failure."""

    def run_sync(self, export):
        from unittest import mock
        ctx = FakeContext([{"name": "s", "value": "renewed", "domain": "account.jamestownnybpu.gov"}])
        ctx.new_page = lambda: mock.MagicMock()
        browser = mock.MagicMock()
        browser.new_context.return_value = ctx
        pw = mock.MagicMock()
        pw.__enter__.return_value.chromium.launch.return_value = browser
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp) / "secret" / "bpu-session.json"
            auth.parent.mkdir()
            auth.write_text('{"cookies":[{"name":"s","value":"old","domain":"account.jamestownnybpu.gov"}]}')
            inbox = Path(tmp) / "inbox"
            with mock.patch("playwright.sync_api.sync_playwright", return_value=pw), \
                 mock.patch.object(portal_sync, "export_meter", side_effect=export), \
                 mock.patch.object(portal_sync, "normalized_csv", return_value=b"x"):
                outcome = portal_sync.sync_once(auth, inbox, Path(tmp) / "status.json", 7)
            return outcome, json.loads(auth.read_text())["cookies"][0]["value"]

    def test_success_saves_renewed_cookies(self):
        rows = [("m", "2026-12-15T01:00:00", 1.0)]
        outcome, value = self.run_sync(lambda *a, **k: rows)
        self.assertEqual((outcome, value), ("ok", "renewed"))

    def test_login_required_keeps_old_session(self):
        def expired(*a, **k):
            raise portal_sync.LoginRequired("Portal login or verification required")
        outcome, value = self.run_sync(expired)
        self.assertEqual((outcome, value), ("login_required", "old"))
