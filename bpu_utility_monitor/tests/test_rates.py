import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from rates import (ELECTRIC,WATER,SEWER,ETS,electric_base,city_water,statement_list_link,
    statement_document,parse_fac,refresh_rates,price_summary,needs_check,load_rates,checked_link)
from monitor import Publisher

ELECTRIC_HTML = """<table><tr><th></th><th>Residential Service</th><th>Commercial</th></tr>
<tr><td>Basic Service Charge per month</td><td>$8.66</td><td>$10.22</td></tr>
<tr><td>Energy Charge per kWh</td><td>$0.05224</td><td>$0.07103</td></tr>
<tr><td>FAC Energy Charge per kWh</td><td>Variable Monthly Typically $0.03+</td></tr></table>"""
WATER_HTML = """<table><tr><td><a href="district.pdf">City of Jamestown (PDF)</a></td>
<td>$4.96</td><td>$4.96 - $112.94</td><td>$2.42</td></tr>
<tr><td>Town of Busti</td><td>$9.92</td><td>$100</td><td>$4.84</td></tr></table>"""
SEWER_HTML = WATER_HTML.replace('$4.96','$3.97').replace('$2.42','$3.44')
INDEX = """<table><tr><td><a>City of Jamestown</a></td><td>7</td>
<td><a href="searchShortcutEffectiveAction.cfm?opaque%25token">[Statements]</a></td></tr>
<tr><td>Other City</td><td>7</td><td><a href="wrong">[Statements]</a></td></tr></table>"""
LIST = """<h2>Results For City of Jamestown</h2>
Service Type: ELECTRIC, PSC Number: 7, Status: EFFECTIVE
<table><tr><td>FAC</td><td>Fuel Adjustment Statement</td><td>185</td><td></td>
<td>12/04/2026</td><td>12/09/2026</td><td><a href="showPDF.cfm?a%25b">STATEMENT 185.PDF</a></td></tr>
<tr><td>FAC</td><td>Fuel Adjustment Statement</td><td>186</td><td></td>
<td>01/04/2027</td><td>01/09/2027</td><td><a href="showPDF.cfm?new">STATEMENT 186.PDF</a></td></tr></table>"""
# Synthetic excerpt preserving the actual document's headings/number format.
FAC_TEXT = """P.S.C. No. 7 Electricity Statement Type: FAC
CITY OF JAMESTOWN, NEW YORK Statement No. 185
Initial Effective Date: December 9, 2026
Applicable to S.C. No. 1........ $0.03604
Applicable to S.C. Nos. 2, 3, 4, and 5 ... $0.03604
Applicable to S.C. No. 6 ........ $0.02998"""
D = dt.date(2026,12,16)
class RateTests(unittest.TestCase):
    def test_tariff_tables(self):
        self.assertEqual(electric_base(ELECTRIC_HTML)['rate'],'0.05224')
        self.assertEqual(city_water(WATER_HTML,WATER)['rate'],'2.42')
        self.assertEqual(city_water(SEWER_HTML,SEWER)['rate'],'3.44')
        with self.assertRaises(ValueError):city_water(WATER_HTML.replace('City of Jamestown','Town of Busti'),WATER)
        with self.assertRaises(ValueError):electric_base(ELECTRIC_HTML.replace('Residential Service','Unknown'))
    def test_fac_links_and_pdf(self):
        l=statement_list_link(INDEX)
        self.assertTrue(l.endswith('searchShortcutEffectiveAction.cfm?opaque%25token'))
        date,num,pdf=statement_document(LIST,l,D)
        self.assertEqual((date,num),(dt.date(2026,12,9),185))
        self.assertTrue(pdf.endswith('showPDF.cfm?a%25b'))
        self.assertEqual(parse_fac(FAC_TEXT,date,num)['rate'],'0.03604')
        for invalid in (FAC_TEXT.replace('No. 1........','No. 10........'),FAC_TEXT.replace('Statement No. 185','Statement No. 184'),FAC_TEXT.replace('December 9','December 8')):
            with self.assertRaises(ValueError):parse_fac(invalid,date,num)
        with self.assertRaises(ValueError):checked_link(ETS,'https://example.com/showPDF.cfm','showPDF.cfm')
        with self.assertRaises(ValueError):statement_document(LIST.replace('Status: EFFECTIVE','Status: PENDING'),l,D)
        with self.assertRaises(ValueError):statement_document(LIST,l,dt.date(2026,12,1))
    def test_schedule_and_retained_data(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'rates.json'
            requests=[]
            def get(url):
                requests.append(url)
                return {ELECTRIC:ELECTRIC_HTML,WATER:WATER_HTML,SEWER:SEWER_HTML}[url].encode()
            def fac(today):
                requests.append('fac')
                return parse_fac(FAC_TEXT,dt.date(2026,12,9),185)
            refresh_rates(path,D,get,fac)
            self.assertEqual(len(requests),4)
            self.assertEqual(price_summary(path,D)['rate_status'],'verified')
            refresh_rates(path,D,get,fac)
            refresh_rates(path,D+dt.timedelta(days=1),get,fac)
            self.assertEqual(len(requests),4)
            january=dt.date(2027,1,1)
            refresh_rates(path,january,get,fac)
            self.assertEqual(len(requests),8)
            self.assertIn('awaiting',price_summary(path,january)['rate_status'])
            refresh_rates(path,january+dt.timedelta(days=1),get,fac)
            self.assertEqual(requests[-1],'fac');self.assertEqual(len(requests),9)
            def broken(today):raise OSError()
            refresh_rates(path,january+dt.timedelta(days=2),get,broken)
            self.assertEqual(load_rates(path)['fac']['rate'],'0.03604')
            self.assertIn('failed',load_rates(path)['fac']['status'])
            def newest(today):
                return {'rate':'0.04000','effective':'2027-01-09','statement':186,'source':ETS}
            refresh_rates(path,dt.date(2027,1,9),get,newest)
            self.assertAlmostEqual(price_summary(path,dt.date(2027,1,9))['electricity_price'],0.09224)
            self.assertEqual(price_summary(path,dt.date(2027,1,9))['rate_status'],'verified')
            self.assertFalse(needs_check(load_rates(path)['fac'],'fac',dt.date(2027,1,10)))
    def test_seed_and_mqtt(self):
        with tempfile.TemporaryDirectory() as temp:
            data=price_summary(Path(temp)/'rates.json',D)
            self.assertAlmostEqual(data['electricity_price'],0.08828)
            self.assertAlmostEqual(data['water_price'],2.42/748)
            self.assertAlmostEqual(data['water_sewer_price'],5.86/748)
            self.assertIn('retained',data['rate_status'])
            p=Publisher.__new__(Publisher);p.node=p.base='bpu_utility_monitor';p.prefix='homeassistant'
            msgs={}
            p.send=lambda topic,payload: (msgs.update({topic:payload}) or True)
            self.assertTrue(p.publish_rates(data))
            for id,uom in [('electricity_price','USD/kWh'),('water_price','USD/gal'),('water_sewer_price','USD/gal')]:
                cfg=json.loads(msgs['homeassistant/sensor/bpu_utility_monitor_'+id+'/config'])
                self.assertEqual(cfg['unit_of_measurement'],uom)
                self.assertEqual(cfg['default_entity_id'],'sensor.bpu_utility_monitor_'+id)
                self.assertNotIn('device_class',cfg)
                self.assertIn(id,json.loads(msgs[cfg['state_topic']]))
if __name__=='__main__':unittest.main()
