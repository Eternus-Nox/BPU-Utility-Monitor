import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from monitor import parse_csv, normalized_csv, connect, import_file, summarize
from portal_sync import build_export_url, PortalError, atomic_write

SAMPLE='/api/shared/interval?account_number=test-account&start_date=2026-01-01T00%3A00-05%3A00&end_date=2026-01-07T23%3A59-05%3A00&service_category=ELECTRIC&format=csv&meter_id=test-meter&period=Hourly'
HEADER='Device Name,Reading Time,Consumption For Account test-account,Consumption Unit,Hourly Temperature,Meter Read Status\n'
WATER='Device Name,Reading Time,Consumption For Account test-account,Consumption Unit,Daily High Temperature,Daily Low Temperature,Meter Read Status\n'
class PortalTests(unittest.TestCase):
    def test_export_url(self):
        url,meter=build_export_url(SAMPLE,'ELECTRIC','Hourly',dt.date(2026,3,7),dt.date(2026,3,9))
        q=parse_qs(urlsplit(url).query)
        self.assertEqual(meter,'test-meter')
        self.assertEqual(q['start_date'],['2026-03-07T00:00-05:00'])
        self.assertEqual(q['end_date'],['2026-03-09T23:59-04:00'])
        self.assertEqual(q['account_number'],['test-account'])
    def test_url_reject_wrong_host(self):
        for href in ['https://wrong.example'+SAMPLE,'https://account.jamestownnybpu.gov.evil.example'+SAMPLE,'//wrong.example'+SAMPLE,SAMPLE+'&meter_id=other']:
            with self.assertRaises(PortalError): build_export_url(href,'ELECTRIC','Hourly',dt.date(2026,1,1),dt.date(2026,1,7))
    def test_url_reject_wrong_period_or_service(self):
        for cat,period in [('ELECTRIC','Daily'),('WATER','Hourly')]:
            with self.assertRaises(PortalError): build_export_url(SAMPLE,cat,period,dt.date(2026,1,1),dt.date(2026,1,7))
    def test_hourly_csv(self):
        data=(HEADER+'test-meter-KWH,2026-01-01T01:00:00,2.25,kWh,30,\n').encode()
        rows=parse_csv(data,'Hourly')
        self.assertEqual(rows[0],('test-meter-KWH','2026-01-01T01:00:00','2.25','kWh',30.0,'',None,None))
        self.assertEqual(rows,parse_csv(normalized_csv(rows)))
    def test_daily_csv(self):
        data=(WATER+'test-water-CCF,2026-01-01,0.5,CCF,40,25,\n').encode()
        rows=parse_csv(data,'Daily')
        self.assertEqual(rows[0][6:],(40,25))
        self.assertEqual(rows,parse_csv(normalized_csv(rows)))
    def test_csv_reject_invalid(self):
        for bad in [b'<html>login</html>',(HEADER+'meter,2026-01-01,3,kWh,30,\n').encode(),(HEADER+'meter,2026-01-01T01:00:00,NaN,kWh,30,\n').encode()]:
            with self.assertRaises(ValueError): parse_csv(bad,'Hourly')
    def test_csv_import_and_dedupe(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'report.csv'
            atomic_write(path,(WATER+'test-water-CCF,2026-01-01,0.5,CCF,40,25,\n').encode())
            with connect(':memory:') as db:
                self.assertEqual(import_file(db,path),1)
                self.assertEqual(import_file(db,path),0)
                self.assertEqual(summarize(db,'CCF')['imported_total_gallons'],374)
    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'data.json';atomic_write(path,b'{"status":"ok"}')
            self.assertEqual(json.loads(path.read_text())['status'],'ok')
            self.assertEqual(len(list(Path(temp).iterdir())),1)
if __name__=='__main__':unittest.main()
