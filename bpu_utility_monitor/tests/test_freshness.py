import datetime as dt
import json
import unittest
from urllib.parse import parse_qs,urlsplit
from monitor import TZ,Publisher,connect,parse_text,summarize
from portal_sync import PAGES,build_export_url,PortalError
from test_portal import SAMPLE

class FreshnessTests(unittest.TestCase):
    def setUp(self):
        self.now=dt.datetime(2026,12,16,18,30,tzinfo=TZ)
    def test_both_hourly_request_and_end_now(self):
        self.assertEqual([x[2] for x in PAGES.values()],['Hourly','Hourly'])
        url,_=build_export_url(SAMPLE,'ELECTRIC','Hourly',dt.date(2026,12,10),self.now.date(),self.now)
        q=parse_qs(urlsplit(url).query)
        self.assertEqual(q['end_date'],['2026-12-16T18:30-05:00'])
        water=SAMPLE.replace('ELECTRIC','WATER')
        self.assertIn('period=Hourly',build_export_url(water,'WATER','Hourly',self.now.date(),self.now.date(),self.now)[0])
        with self.assertRaises(PortalError):
            build_export_url(SAMPLE,'ELECTRIC','Hourly',self.now.date(),self.now.date(),self.now-dt.timedelta(days=1))
    def test_yesterday_not_today(self):
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',parse_text('X 2026-12-15T23:00:00 2.25 kWh 30'))
            s=summarize(db,now=self.now)
            self.assertEqual(s['latest_day'],'2026-12-15')
            self.assertEqual(s['today_hour_count'],0)
            self.assertIsNone(s['today_usage'])
            self.assertEqual(s['latest_interval_time'],'2026-12-15T23:00:00-05:00')
            self.assertEqual(s['latest_interval_age_hours'],19.5)
            self.assertIn('Delayed',s['reading_freshness'])
    def test_today_zero_is_valid_and_reports_latest_hour(self):
        with connect(':memory:') as db:
            rows=parse_text('X 2026-12-15T23:00:00 2.25 kWh 30\nX 2026-12-16T17:00:00 0 kWh 30')
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',rows)
            s=summarize(db,now=self.now)
            self.assertEqual(s['today_usage'],0)
            self.assertEqual(s['today_hour_count'],1)
            self.assertEqual(s['latest_interval_age_hours'],1.5)
            self.assertIn('Recent',s['reading_freshness'])
            self.assertEqual(s['hourly_usage']['2026-12-16T17:00:00'],0)
    def test_mixed_water_no_double_count(self):
        with connect(':memory:') as db:
            rows=parse_text('water-CCF 2026-12-15 1 CCF 45 30\nwater-GAL 2026-12-15T17:00:00 100 gal 30\nwater-GAL 2026-12-16T16:00:00 10 gal 32\nwater-CCF 2026-12-16T16:00:00 0.013368984 CCF 32\nwater-GAL 2026-12-16T17:00:00 5 gal 31')
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',rows)
            s=summarize(db,'CCF',now=self.now)
            self.assertAlmostEqual(s['imported_total_gallons'],763,places=3)
            self.assertAlmostEqual(s['today_gallons'],15,places=3)
            self.assertEqual(s['today_hour_count'],2)
            self.assertEqual(s['latest_interval_gallons'],5)
            self.assertEqual(s['hourly_gallons']['2026-12-16T17:00:00'],5)
            p=Publisher.__new__(Publisher);p.node=p.base='bpu_utility_monitor';p.prefix='homeassistant'
            msgs={};p.send=lambda topic,payload:(msgs.update({topic:payload}) or True)
            p.publish(s,'water','CCF')
            cfg=json.loads(msgs['homeassistant/sensor/bpu_utility_monitor_water_consumption/config'])
            self.assertEqual(cfg['unit_of_measurement'],'gal')
            self.assertEqual(json.loads(msgs[cfg['state_topic']])['imported_total_gallons'],s['imported_total_gallons'])
    def test_daily_and_hourly_today_do_not_double_count(self):
        with connect(':memory:') as db:
            rows=parse_text('water 2026-12-16 0.1 CCF 45 30\nwater 2026-12-16T16:00:00 0.08 CCF 32\nwater 2026-12-16T17:00:00 0.07 CCF 31')
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',rows)
            s=summarize(db,'CCF',now=self.now)
            self.assertEqual(s['today_usage'],0.15)
            self.assertEqual(s['imported_total'],0.15)
            self.assertIsNone(s['last_full_day'])
    def test_daily_only_today_does_not_fake_hour(self):
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',parse_text('water 2026-12-16 0.1 CCF 45 30'))
            s=summarize(db,'CCF',now=self.now)
            self.assertIsNone(s['today_gallons'])
            self.assertIsNone(s['latest_interval_time'])
            self.assertEqual(s['reading_freshness'],'No hourly readings')
if __name__=='__main__':unittest.main()
