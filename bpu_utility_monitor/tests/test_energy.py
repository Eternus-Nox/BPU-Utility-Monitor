import json
import unittest
from monitor import Publisher, connect, parse_text, summarize

class EnergyTests(unittest.TestCase):
    def publisher(self):
        p = Publisher.__new__(Publisher)
        p.node = p.base = 'bpu_utility_monitor'
        p.prefix = 'homeassistant'
        messages = {}
        def send(topic, payload):
            messages[topic] = payload
            return True
        p.send = send
        return p,messages

    def test_grid_discovery_and_state(self):
        p, messages = self.publisher()
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',parse_text('X 2026-12-11T01:00:00 2.5 kWh 30\nX 2026-12-11T02:00:00 4 kWh 31'))
            summary = summarize(db)
            self.assertTrue(p.publish(summary,'electricity','kWh'))
            grid = json.loads(messages['homeassistant/sensor/bpu_utility_monitor_electricity_grid_consumption/config'])
            self.assertEqual(grid['device_class'],'energy')
            self.assertEqual(grid['state_class'],'total')
            self.assertEqual(grid['unit_of_measurement'],'kWh')
            self.assertEqual(grid['value_template'],'{{ value_json.imported_total }}')
            self.assertEqual(grid['default_entity_id'],'sensor.bpu_utility_monitor_electricity_grid_consumption')
            self.assertEqual(json.loads(messages[grid['state_topic']])['imported_total'],6.5)
            snap = json.loads(messages['homeassistant/sensor/bpu_utility_monitor_electricity_latest_day_usage/config'])
            self.assertNotIn('state_class',snap)
            db.execute("UPDATE readings SET usage='1.5' WHERE stamp LIKE '%T01:%'")
            p.publish(summarize(db),'electricity','kWh')
            self.assertEqual(json.loads(messages[grid['state_topic']])['imported_total'],5.5)

    def test_water_does_not_publish_electricity_grid(self):
        p, messages = self.publisher()
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',parse_text('X 2026-12-11 0.25 CCF 40 30'))
            self.assertTrue(p.publish(summarize(db,'CCF'),'water','CCF'))
            self.assertFalse(any('grid_consumption' in t for t in messages))
            water=json.loads(messages['homeassistant/sensor/bpu_utility_monitor_water_consumption/config'])
            self.assertEqual(water['device_class'],'water')
            self.assertEqual(water['state_class'],'total')
            self.assertEqual(water['unit_of_measurement'],'gal')
            self.assertEqual(water['default_entity_id'],'sensor.bpu_utility_monitor_water_consumption')
            self.assertEqual(water['value_template'],'{{ value_json.imported_total_gallons }}')
            self.assertEqual(json.loads(messages[water['state_topic']])['imported_total_gallons'],187)
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',parse_text('X 2026-12-12 0.5 CCF 40 30'))
            p.publish(summarize(db,'CCF'),'water','CCF')
            self.assertEqual(json.loads(messages[water['state_topic']])['imported_total_gallons'],561)
            db.execute("UPDATE readings SET usage='0.4' WHERE stamp='2026-12-12'")
            p.publish(summarize(db,'CCF'),'water','CCF')
            self.assertAlmostEqual(json.loads(messages[water['state_topic']])['imported_total_gallons'],486.2)

    def test_alternate_gallon_reports_do_not_overwrite_water_tracker(self):
        p, messages = self.publisher()
        with connect(':memory:') as db:
            db.executemany('INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)',parse_text('X 2026-12-11 187 gal 40 30'))
            self.assertTrue(p.publish(summarize(db,'gal'),'water_gallons','gal'))
            self.assertFalse(any('water_consumption/config' in t for t in messages))

if __name__ == '__main__':
    unittest.main()
