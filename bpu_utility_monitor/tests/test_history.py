import datetime as dt
import importlib.util
import json
import unittest
from pathlib import Path

from history import packets, utc_hour, remember_rates, rate_lookup
from monitor import Publisher, connect, parse_text, summary_rows

spec = importlib.util.spec_from_file_location("bpu_payload", Path(__file__).with_name("snapshot_reader.py"))
payload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(payload)
NOW = dt.datetime(2026,12,16,23,54,tzinfo=dt.UTC)
NODE = "bpu_utility_monitor"


def row(stamp, usage):
    return {"stamp":stamp, "usage":str(usage)}


def decoded(packets_by_month):
    result = []
    for suffix, packet in packets_by_month.items():
        _, points = payload.decode(f"{NODE}/history/v1/{suffix}", packet, NODE, NOW)
        result.extend(points)
    return result


class HistoricalTests(unittest.TestCase):
    def test_hourly_timestamps_not_import_time(self):
        rows = [row("2026-12-15T00:00:00", 2.4),row("2026-12-15T01:00:00", 3.1),
                row("2026-12-15", 65.08)]
        points = decoded(packets(rows,"electricity",NOW))
        self.assertEqual([p["state"] for p in points], [0, 2.4, 3.1])
        self.assertEqual([p["sum"] for p in points], [0,2.4,5.5])
        self.assertEqual([p["start"].hour for p in points], [4,5,6])
        self.assertEqual(points[1]["start"].day,15)

    def test_water_only_hourly_and_conversion(self):
        rows=[row("2026-12-15",1),row("2026-12-15T01:00:00",0.25)]
        points=decoded(packets(rows,"water",NOW))
        self.assertEqual(points[-1]["sum"],187)
        self.assertEqual(packets([row("2026-12-15",1)],"water",NOW),{})

    def test_revisions_and_month_boundary(self):
        rows=[row("2026-11-30T18:00:00",2),row("2026-11-30T20:00:00",4),
              row("2026-12-01T00:00:00",5)]
        first=packets(rows,"electricity",NOW)
        self.assertEqual(set(first),{"electricity/2026-11","electricity/2026-12"})
        self.assertEqual(decoded(first)[-1]["sum"],11)
        rows[0]["usage"]="1"
        second=packets(rows,"electricity",NOW)
        self.assertEqual(decoded(second)[-1]["sum"],10)
        self.assertNotEqual(first["electricity/2026-12"],second["electricity/2026-12"])

    def test_gap_boundaries_allow_earlier_backfill(self):
        old=decoded(packets([row("2026-12-15T10:00:00",3)],"electricity",NOW))
        new=decoded(packets([row("2026-12-15T06:00:00",2),row("2026-12-15T10:00:00",3)],"electricity",NOW))
        self.assertEqual(old[0]["start"],new[-2]["start"])
        self.assertEqual(new[-2]["sum"],2)
        self.assertEqual(new[-1]["sum"],5)
        self.assertEqual(len(new),4) # no made-up hourly usage between runs

    def test_dst_and_incomplete_hours(self):
        self.assertIsNone(utc_hour("2026-11-01T01:00:00"))
        self.assertIsNone(utc_hour("2026-03-08T02:00:00"))
        self.assertEqual(packets([row("2026-12-16T18:00:00",4)],"electricity",NOW),{})
        self.assertEqual(utc_hour("2026-07-01T01:00:00").hour,5)

    def test_cost_rates_not_retroactive_and_water(self):
        db=connect(":memory:")
        rates={"electricity_price":.09,"water_ccf":2.42,"sewer_ccf":3.44}
        remember_rates(db,rates,dt.datetime(2026,12,14,18,tzinfo=dt.UTC))
        rates["electricity_price"]=.10
        remember_rates(db,rates,dt.datetime(2026,12,15,18,tzinfo=dt.UTC))
        rows=[row("2026-12-13T00:00:00",10),row("2026-12-14T00:00:00",10),row("2026-12-15T00:00:00",10)]
        rows.insert(0,row("2026-11-30T00:00:00",10))
        points=decoded(packets(rows,"electricity_cost",NOW,rate_lookup(db,"electricity_cost")))
        # Earlier days of the first observed month use that month's rate; November stays unpriced.
        self.assertAlmostEqual(points[-1]["sum"],2.8)
        self.assertEqual([p["state"] for p in points if p["state"]], [.9,.9,1])
        water=decoded(packets([row("2026-12-15T00:00:00",1)],"water_sewer_cost",NOW,rate_lookup(db,"water_sewer_cost")))
        self.assertAlmostEqual(water[-1]["sum"],5.86)

    def test_monthly_service_charge_spread_over_hours(self):
        db=connect(":memory:")
        rates={"electricity_price":.1,"water_ccf":2.42,"sewer_ccf":3.44,
               "electricity_service":7.44,"water_service":4.96,"sewer_service":3.97}
        remember_rates(db,rates,dt.datetime(2026,12,15,18,tzinfo=dt.UTC))
        rows=[row("2026-12-15T00:00:00",10),row("2026-12-15T01:00:00",0)]
        points=decoded(packets(rows,"electricity_cost",NOW,rate_lookup(db,"electricity_cost"),
                               rate_lookup(db,"electricity_cost:service")))
        hourly=7.44/(31*24)
        self.assertAlmostEqual(points[-1]["sum"],1+2*hourly)
        water=decoded(packets([row("2026-12-15T00:00:00",1)],"water_sewer_cost",NOW,rate_lookup(db,"water_sewer_cost"),
                              rate_lookup(db,"water_sewer_cost:service")))
        self.assertAlmostEqual(water[-1]["sum"],5.86+(4.96+3.97)/(31*24))
        # Without a remembered service charge, usage cost alone.
        plain=decoded(packets(rows,"electricity_cost",NOW,rate_lookup(db,"electricity_cost"),None))
        self.assertAlmostEqual(plain[-1]["sum"],1)

    def test_reject_bad_packet(self):
        good=packets([row("2026-12-15T00:00:00",3)],"electricity",NOW)["electricity/2026-12"]
        topic=f"{NODE}/history/v1/electricity/2026-12"
        for replacement in [float("nan"),-1,True,10]:
            bad=json.loads(good)
            bad["rows"][-1][2]=replacement
            with self.assertRaises(ValueError):
                payload.decode(topic,json.dumps(bad),NODE,NOW)
        bad=json.loads(good)
        bad["rows"][-1][0]="2026-12-31T00:00:00+00:00"
        with self.assertRaises(ValueError):
            payload.decode(topic,json.dumps(bad),NODE,NOW)

    def test_publisher_replay_changed_only(self):
        db=connect(":memory:")
        db.executemany("INSERT INTO readings VALUES(?,?,?,?,?,?,?,?)",
            parse_text("X 2026-12-15T01:00:00 2 kWh 32\nY 2026-12-15T00:00:00 50 gal 32"))
        p=Publisher.__new__(Publisher)
        p.base=NODE; p.history_sent={}; p.connection_generation=1
        sent=[]
        p.send=lambda t,b: sent.append((t,b)) or True
        self.assertTrue(p.publish_history(db,NOW))
        self.assertEqual(len(sent),2)
        self.assertTrue(p.publish_history(db,NOW))
        self.assertEqual(len(sent),2)
        p.connection_generation=2
        self.assertTrue(p.publish_history(db,NOW))
        self.assertEqual(len(sent),4)
        db.execute("UPDATE readings SET usage='3' WHERE unit='kWh'")
        p.publish_history(db,NOW)
        self.assertEqual(len(sent),5)
        self.assertEqual(decoded({"electricity/2026-12":sent[-1][1]})[-1]["sum"],3)


if __name__ == "__main__":
    unittest.main()
