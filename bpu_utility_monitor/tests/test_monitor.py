import os
import unittest
import tempfile
import sqlite3
from pathlib import Path
from monitor import parse_text, connect, summarize, import_pdf

class Tests(unittest.TestCase):
    def test_sample(self):
        data = '\n'.join(f'example-kwh 2026-12-11T{i:02}:00:00 2.5 kWh 33' for i in range(24))
        rows = parse_text(data)
        self.assertEqual(len(rows),24)
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)', rows)
            result = summarize(db)
            self.assertEqual(result['last_full_day_usage'],60)
            self.assertEqual(result['reading_count'],24)
            self.assertEqual(result['latest_temperature'],33)
    def test_invalid(self):
        with self.assertRaises(ValueError): parse_text('X 2026-12-11T00:00:00 INVALID kWh')
    def test_duplicate(self):
        line = 'X 2026-12-11T00:00:00 1 kWh 30'
        with self.assertRaises(ValueError): parse_text(line+'\n'+line)
    def test_partial_day(self):
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)', parse_text('X 2026-12-11T01:00:00 1.5 kWh 30'))
            result = summarize(db)
            self.assertEqual(result['latest_day_hours'],1)
            self.assertIsNone(result['last_full_day_usage'])
    def test_water_daily(self):
        data = 'example-water 2026-01-01 0.25 CCF 40 30\nexample-water 2026-01-02 0.5 CCF 45 35'
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)', parse_text(data))
            result = summarize(db,'CCF')
            self.assertEqual(result['imported_total'],0.75)
            self.assertEqual(result['imported_total_gallons'],561)
            self.assertEqual(result['latest_day_gallons'],374)
            self.assertEqual(result['average_complete_day_gallons'],280.5)
            self.assertEqual(result['latest_high_temperature'],45)
            self.assertEqual(result['latest_low_temperature'],35)
            self.assertIsNone(result['latest_interval_time'])
            self.assertIsNone(result['latest_day_hours'])
    def test_overlapping_daily_hourly(self):
        with connect(':memory:') as db:
            data = 'example-water 2026-01-01 0.25 CCF 40 30\nexample-water 2026-01-01T00:00:00 0.15 CCF 30'
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)', parse_text(data))
            result = summarize(db,'CCF')
            self.assertEqual(result['imported_total'],0.25)
            self.assertEqual(result['reading_count'],2)
            self.assertEqual(result['latest_day_source'],'reported daily')
    def test_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'old.sqlite3'
            with sqlite3.connect(path) as old:
                old.execute('CREATE TABLE readings (meter TEXT NOT NULL, stamp TEXT NOT NULL, usage TEXT NOT NULL, unit TEXT NOT NULL, temperature REAL, status TEXT NOT NULL, PRIMARY KEY (meter,stamp,unit))')
                old.execute("INSERT INTO readings VALUES ('e', '2026-01-01T00:00:00', '2', 'kWh', 40, '')")
            with connect(path) as db:
                self.assertEqual(summarize(db)['imported_total'],2)
                cols = {r[1] for r in db.execute('PRAGMA table_info(readings)')}
                self.assertTrue({'high_temperature','low_temperature'} <= cols)
    def test_user_water_sample(self):
        file = os.getenv('TEST_WATER_PDF')
        if not file: self.skipTest('No locally supplied water PDF')
        with connect(':memory:') as db:
            count = import_pdf(db,Path(file))
            self.assertGreater(count,0)
            self.assertEqual(import_pdf(db,Path(file)),0)
            stats = summarize(db,'CCF')
            self.assertEqual(stats['reading_count'],count)
            if os.getenv('TEST_EXPECTED_WATER_COUNT'):
                self.assertEqual(count,int(os.environ['TEST_EXPECTED_WATER_COUNT']))
            if os.getenv('TEST_EXPECTED_WATER_CCF'):
                self.assertAlmostEqual(stats['imported_total'],float(os.environ['TEST_EXPECTED_WATER_CCF']))
    def test_user_sample(self):
        file = os.getenv('TEST_BPU_PDF')
        if not file: self.skipTest('No locally supplied sample PDF')
        with connect(':memory:') as db:
            count = import_pdf(db,Path(file))
            self.assertGreater(count, 0)
            if os.getenv('TEST_EXPECTED_COUNT'):
                self.assertEqual(count, int(os.environ['TEST_EXPECTED_COUNT']))
            self.assertEqual(import_pdf(db,Path(file)),0)
            stats = summarize(db)
            self.assertEqual(stats['reading_count'], count)
            if os.getenv('TEST_EXPECTED_TOTAL'):
                self.assertAlmostEqual(stats['imported_total'], float(os.environ['TEST_EXPECTED_TOTAL']))

if __name__=='__main__': unittest.main()
