"""Jamestown BPU text-PDF importer and read-only MQTT bridge."""
from __future__ import annotations
import csv
import io
import datetime as dt
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

LOG = logging.getLogger('bpu')
TZ = ZoneInfo('America/New_York')
NUMBER = r'-?(?:\d+(?:\.\d+)?|\.\d+)'
ROW = re.compile(rf'^\s*(\S+)\s+(\d{{4}}-\d{{2}}-\d{{2}}(?:T\d{{2}}:\d{{2}}:\d{{2}})?)\s+({NUMBER})\s+(kWh|CCF|gal(?:lons?)?)\s*(.*)$', re.I)
ROW_HINT = re.compile(r'\d{4}-\d{2}-\d{2}')
UNITS = {'kwh': 'kWh', 'ccf': 'CCF', 'gal':'gal', 'gallon':'gal', 'gallons':'gal'}


def parse_text(text: str):
    rows = []
    seen = set()
    for line in text.splitlines():
        if not ROW_HINT.search(line):
            continue
        match = ROW.fullmatch(line)
        if not match:
            raise ValueError('Unrecognized interval row; import refused to avoid silently dropping data')
        meter, stamp, raw, unit, tail = match.groups()
        hourly = 'T' in stamp
        if hourly:
            timestamp = dt.datetime.fromisoformat(stamp)
            if timestamp.minute or timestamp.second:
                raise ValueError('Only hourly and daily interval reports are supported')
        else:
            dt.date.fromisoformat(stamp)
        value = Decimal(raw)
        if not value.is_finite() or value < 0:
            raise ValueError('Unsupported negative or nonfinite usage reading')
        unit = UNITS[unit.lower()]
        # Meter plus timestamp: do not guess which DST occurrence the report represents.
        key = (meter, stamp, unit)
        if key in seen:
            raise ValueError('Repeated interval timestamp; ambiguous data requires review')
        seen.add(key)
        parts = tail.split(maxsplit=2 if not hourly else 1)
        temp = high = low = None
        status = tail.strip()
        if hourly and parts and re.fullmatch(NUMBER, parts[0]):
            temp = float(parts[0])
            status = parts[1] if len(parts) > 1 else ''
        elif not hourly and len(parts) >= 2 and all(re.fullmatch(NUMBER, p) for p in parts[:2]):
            high, low = map(float, parts[:2])
            if high < low:
                raise ValueError('Daily high temperature is lower than low temperature')
            status = parts[2] if len(parts) > 2 else ''
        rows.append((meter, stamp, str(value), unit, temp, status, high, low))
    if not rows:
        raise ValueError('No recognizable hourly interval readings found')
    return rows


def parse_csv(raw: bytes, expected_period=None):
    """Parse a BPU-style CSV or our normalized CSV. Never assume column order."""
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('utf-16') if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else raw.decode('cp1252')
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=',;\t')
    except csv.Error:
        dialect = 'excel'
    reader = csv.reader(io.StringIO(text), dialect=dialect)
    try:
        original_header = next(reader)
    except StopIteration as exc:
        raise ValueError('Empty CSV') from exc
    headers = [' '.join(h.strip().lower().split()) for h in original_header]
    def col(names, required=True, prefix=None):
        found = [i for i,h in enumerate(headers) if h in names or (prefix is not None and h.startswith(prefix))]
        if len(found) == 1:
            return found[0]
        if not found and not required:
            return None
        raise ValueError('Missing or ambiguous CSV column')
    meter = col({'device name','meter','meter name'})
    reading = col({'reading time','timestamp','reading date'})
    usage = col({'consumption','usage'},prefix='consumption for account ')
    unit = col({'consumption unit','unit'})
    temp = col({'hourly temperature','temperature'},False)
    high = col({'daily high temperature','high temperature'},False)
    low = col({'daily low temperature','low temperature'},False)
    status = col({'meter read status','status'},False)
    result, seen = [], set()
    for row in reader:
        if not row or not any(x.strip() for x in row): continue
        if len(row) != len(headers): raise ValueError('CSV row width differs from header')
        def get(i): return row[i].strip() if i is not None else ''
        def as_temp(i):
            value = get(i)
            if not value: return None
            if not re.fullmatch(NUMBER,value): raise ValueError('Invalid temperature')
            return float(value)
        device = get(meter)
        if not device or len(device)>200: raise ValueError('Missing or oversized device name')
        stamp = get(reading)
        date_only = bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}',stamp))
        if date_only:
            day = dt.date.fromisoformat(stamp)
            timestamp = None
        else:
            try:
                timestamp = dt.datetime.fromisoformat(stamp.replace('Z','+00:00'))
            except ValueError:
                try: timestamp=dt.datetime.strptime(stamp,'%m/%d/%Y %H:%M:%S')
                except ValueError as exc: raise ValueError('Unrecognized CSV timestamp') from exc
            if timestamp.tzinfo is not None: timestamp=timestamp.astimezone(TZ).replace(tzinfo=None)
            day=timestamp.date()
        if expected_period == 'Daily' or date_only:
            if expected_period == 'Hourly': raise ValueError('Daily row in hourly report')
            if timestamp and timestamp.time() != dt.time(): raise ValueError('Non-midnight date in daily report')
            stamp = day.isoformat()
        else:
            if timestamp is None or timestamp.minute or timestamp.second or timestamp.microsecond:
                raise ValueError('Non-hourly interval in report')
            stamp = timestamp.isoformat(timespec='seconds')
        normalized_unit = UNITS.get(get(unit).lower())
        if not normalized_unit: raise ValueError('Unrecognized consumption unit')
        try: val=Decimal(get(usage))
        except InvalidOperation as exc: raise ValueError('Invalid consumption') from exc
        if not val.is_finite() or val < 0: raise ValueError('Invalid consumption')
        t,h,l=as_temp(temp),as_temp(high),as_temp(low)
        if h is not None and l is not None and h<l: raise ValueError('Invalid daily temperature range')
        key=(device,stamp,normalized_unit)
        if key in seen: raise ValueError('Repeated interval timestamp; review required')
        seen.add(key)
        result.append((device,stamp,str(val),normalized_unit,t,get(status),h,l))
    if not result: raise ValueError('No CSV readings found')
    return result


def normalized_csv(rows):
    buf=io.StringIO(newline='')
    writer=csv.writer(buf)
    writer.writerow(['Device Name','Reading Time','Consumption','Consumption Unit','Hourly Temperature','Meter Read Status','Daily High Temperature','Daily Low Temperature'])
    writer.writerows(rows)
    return buf.getvalue().encode('utf-8')


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript('''
    CREATE TABLE IF NOT EXISTS readings (
      meter TEXT NOT NULL, stamp TEXT NOT NULL, usage TEXT NOT NULL, unit TEXT NOT NULL,
      temperature REAL, status TEXT NOT NULL, high_temperature REAL, low_temperature REAL,
      PRIMARY KEY(meter, stamp, unit));
    CREATE TABLE IF NOT EXISTS imported_files (digest TEXT PRIMARY KEY, imported_at TEXT NOT NULL);
    ''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(readings)')}
    with db:
        for name in ('high_temperature', 'low_temperature'):
            if name not in columns:
                db.execute(f'ALTER TABLE readings ADD COLUMN {name} REAL')
    return db


def import_file(db, path):
    path = Path(path)
    if path.stat().st_size > 50 * 1024 * 1024:
        raise ValueError('Report exceeds 50 MiB import limit')
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if db.execute('SELECT 1 FROM imported_files WHERE digest=?', (digest,)).fetchone():
        return 0
    if path.suffix.lower() == '.csv':
        rows = parse_csv(raw)
    elif path.suffix.lower() == '.pdf':
        # stdin avoids logging the original filename or identifiers in subprocess errors.
        result = subprocess.run(['pdftotext', '-layout', '-', '-'], input=raw, capture_output=True, timeout=60)
        if result.returncode:
            raise ValueError('PDF text extraction failed')
        rows = parse_text(result.stdout.decode('utf-8'))
    else:
        raise ValueError('Unsupported file format')
    with db:
        db.executemany('''INSERT INTO readings (meter,stamp,usage,unit,temperature,status,high_temperature,low_temperature) VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(meter,stamp,unit) DO UPDATE SET usage=excluded.usage,
            temperature=excluded.temperature,status=excluded.status,
            high_temperature=excluded.high_temperature,low_temperature=excluded.low_temperature''', rows)
        db.execute('INSERT INTO imported_files VALUES(?,?)', (digest, dt.datetime.now(dt.UTC).isoformat()))
    return len(rows)


# Compatibility with earlier versions.
import_pdf = import_file


def canonical_water_meter(name):
    # A unit suffix is not a separate physical meter. Do not merge arbitrary IDs.
    return re.sub(r'-(?:CCF|GAL|GALLONS?)$', '', name, flags=re.I)


def summary_rows(db,unit):
    selected=os.getenv('BPU_ELECTRIC_METER' if unit=='kWh' else 'BPU_WATER_METER','').strip()
    if unit=='CCF':
        # Preserve existing CCF history if an hourly water export uses gallons.
        rows=db.execute("SELECT * FROM readings WHERE unit IN ('CCF','gal') ORDER BY stamp").fetchall()
        meters={canonical_water_meter(r['meter']) for r in rows}
        if selected:
            chosen={m for m in meters if m==canonical_water_meter(selected)}
        else:chosen=meters
        if len(chosen)!=1:
            if len(chosen)>1:LOG.warning('Multiple water meters; configure the intended meter')
            return []
        meter=next(iter(chosen));by_stamp={}
        for r in rows:
            if canonical_water_meter(r['meter'])!=meter:continue
            row=dict(r)
            # Prefer original CCF if the same interval was supplied in both units.
            if row['stamp'] in by_stamp and by_stamp[row['stamp']]['original_unit']=='CCF':continue
            row['original_unit']=row['unit']
            if row['unit']=='gal':row['usage']=str(Decimal(row['usage'])/Decimal(748))
            row['unit']='CCF'
            by_stamp[row['stamp']]=row
        return [by_stamp[k] for k in sorted(by_stamp)]
    meters = db.execute('SELECT DISTINCT meter FROM readings WHERE unit=?', (unit,)).fetchall()
    if selected:
        matches=[r[0] for r in meters if r[0]==selected or r[0].startswith(selected+'-')]
        if len(matches)!=1:return []
        selected=matches[0]
    elif len(meters)!=1:
        if len(meters)>1:LOG.warning('Multiple meters found for unit %s; configure the intended meter',unit)
        return []
    else:selected=meters[0][0]
    return db.execute('SELECT * FROM readings WHERE meter=? AND unit=? ORDER BY stamp',(selected,unit)).fetchall()


def summarize(db, unit='kWh', now=None):
    now=(now or dt.datetime.now(TZ)).astimezone(TZ)
    today=now.date().isoformat()
    values=summary_rows(db,unit)
    if not values:return None
    days = {}
    for row in values:
        days.setdefault(row['stamp'][:10], []).append(row)
    latest_day = max(days)
    daily = {}
    complete = {}
    daily_source = {}
    complete_hours = {f'{h:02}' for h in range(24)}
    # Prefer an explicit daily meter report over the sum of overlapping hourly records.
    # Keep both granularities in SQLite, but never double-count a calendar day.
    for day, rs in days.items():
        day_report = next((r for r in rs if 'T' not in r['stamp']), None)
        hours = [r for r in rs if 'T' in r['stamp']]
        hourly_sum=sum((Decimal(r['usage']) for r in hours),Decimal(0))
        if day_report is not None:
            daily[day] = Decimal(day_report['usage'])
            daily_source[day] = 'reported daily'
            if day==today and hours and hourly_sum>daily[day]:
                daily[day]=hourly_sum
                daily_source[day]='hourly sum (current day)'
            if day<today:complete[day]=daily[day]
        else:
            daily[day]=hourly_sum
            daily_source[day]='hourly sum'
            if day<today and len(hours)==24 and {r['stamp'][11:13] for r in hours}==complete_hours:
                complete[day]=daily[day]
    last_complete = max(complete, default=None)
    end = values[-1]
    # A daily report is never presented as a recent hourly reading.
    hourly=[r for r in values if 'T' in r['stamp'] and dt.datetime.fromisoformat(r['stamp'])<=now.replace(tzinfo=None)]
    latest_hour=hourly[-1] if hourly else None
    today_hours=[r for r in hourly if r['stamp'][:10]==today]
    latest_time=dt.datetime.fromisoformat(latest_hour['stamp']).replace(tzinfo=TZ) if latest_hour else None
    age=(now.astimezone(dt.UTC)-latest_time.astimezone(dt.UTC)).total_seconds()/3600 if latest_time else None
    today_sum=sum((Decimal(r['usage']) for r in today_hours),Decimal(0)) if today_hours else None
    freshness=('No hourly readings' if age is None else
               'Delayed (over 2 hours)' if age>2 else 'Recent (within 2 hours)')
    latest_day_report = next((r for r in days[latest_day] if 'T' not in r['stamp']), None)
    primary = latest_day_report if latest_day_report is not None else end
    all_total = sum(daily.values(), Decimal(0))
    daily_average = sum(complete.values(), Decimal(0)) / len(complete) if complete else None
    as_number = lambda val: None if val is None else round(float(val), 4)
    summary = {
        'latest_interval_usage': as_number(Decimal(latest_hour['usage'])) if latest_hour else None,
        'latest_interval_time': latest_time.isoformat() if latest_time else None,
        'latest_interval_age_hours': as_number(age),
        'reading_freshness': freshness,
        'today_date': today,
        'today_usage': as_number(today_sum),
        'today_hour_count': len(today_hours),
        'hourly_usage': {r['stamp']:as_number(Decimal(r['usage'])) for r in hourly[-24:]},
        'latest_day': latest_day, 'latest_day_usage': as_number(daily[latest_day]),
        'latest_day_source': daily_source[latest_day],
        'latest_day_hours': sum('T' in r['stamp'] for r in days[latest_day]) or None,
        'last_full_day': last_complete, 'last_full_day_usage': as_number(complete.get(last_complete)),
        'average_complete_day_usage': as_number(daily_average),
        'complete_day_count': len(complete),
        'imported_total': as_number(all_total),
        'reading_count': len(values), 'zero_intervals': sum(Decimal(r['usage']) == 0 for r in values),
        'latest_temperature': latest_hour['temperature'] if latest_hour else None,
        'latest_high_temperature': latest_day_report['high_temperature'] if latest_day_report else None,
        'latest_low_temperature': latest_day_report['low_temperature'] if latest_day_report else None,
        'latest_meter_status': primary['status'] or 'not reported',
        'daily_usage': {day:as_number(daily[day]) for day in sorted(daily)[-31:]},
        'last_imported_at': db.execute('SELECT MAX(imported_at) FROM imported_files').fetchone()[0],
    }
    if unit in ('CCF', 'gal'):
        # BPU's portal specifies 1 CCF = 748 US gallons (rounded).
        factor = Decimal(748) if unit == 'CCF' else Decimal(1)
        summary.update({
            'latest_interval_gallons': as_number(Decimal(latest_hour['usage'])*factor) if latest_hour else None,
            'today_gallons': as_number(today_sum*factor) if today_sum is not None else None,
            'hourly_gallons': {r['stamp']:as_number(Decimal(r['usage'])*factor) for r in hourly[-24:]},
            'latest_day_gallons': as_number(daily[latest_day] * factor),
            'last_full_day_gallons': as_number(complete[last_complete] * factor) if last_complete else None,
            'average_complete_day_gallons': as_number(daily_average * factor) if daily_average is not None else None,
            'imported_total_gallons': as_number(all_total * factor),
            'daily_gallons': {day:as_number(daily[day]*factor) for day in sorted(daily)[-31:]},
        })
    return summary


FIELDS = {
    'latest_interval_usage': ('Latest Hour Usage', 'usage', None),
    'latest_interval_time': ('Latest Reading Time', None, 'timestamp'),
    'latest_interval_age_hours': ('Latest Hour Age', 'h', None),
    'reading_freshness': ('Hourly Reading Freshness', None, None),
    'today_date': ('Today Date', None, 'date'),
    'today_usage': ('Today Reported Hourly Usage', 'usage', None),
    'today_hour_count': ('Today Hourly Readings', None, None),
    'latest_day': ('Latest Reading Day', None, None),
    'latest_day_usage': ('Latest Day Usage', 'usage', None),
    'latest_day_source': ('Latest Day Data Source', None, None),
    'latest_day_hours': ('Latest Day Reading Count', 'h', None),
    'last_full_day': ('Last Full Day', None, None),
    'last_full_day_usage': ('Last Full Day Usage', 'usage', None),
    'average_complete_day_usage': ('Average Complete Day Usage', 'usage', None),
    'complete_day_count': ('Complete Day Count', None, None),
    'imported_total': ('Imported History Usage', 'usage', None),
    'reading_count': ('Imported Reading Count', None, None),
    'zero_intervals': ('Imported Zero Reading Count', None, None),
    'latest_temperature': ('Latest Outdoor Temperature', '°F', 'temperature'),
    'latest_high_temperature': ('Latest Day High Temperature', '°F', 'temperature'),
    'latest_low_temperature': ('Latest Day Low Temperature', '°F', 'temperature'),
    'latest_meter_status': ('Latest Meter Status', None, None),
    'last_imported_at': ('Last Report Import', None, 'timestamp'),
}

WATER_FIELDS = {
    'latest_interval_gallons': ('Latest Hour Gallons', 'gal', None),
    'today_gallons': ('Today Reported Hourly Gallons', 'gal', None),
    'latest_day_gallons': ('Latest Day Gallons', 'gal', None),
    'last_full_day_gallons': ('Last Full Day Gallons', 'gal', None),
    'average_complete_day_gallons': ('Average Complete Day Gallons', 'gal', None),
    'imported_total_gallons': ('Imported History Gallons', 'gal', None),
}

def history_packets(db, now=None, include_service=None):
    """Monthly hourly-history packets for every kind, built once per scan."""
    from history import packets, rate_lookup, SERVICE
    if include_service is None:
        include_service = os.getenv('BPU_INCLUDE_SERVICE', 'true') == 'true'
    electricity = summary_rows(db, 'kWh')
    water = summary_rows(db, 'CCF')
    built = {}
    for kind, rows in [('electricity', electricity), ('water', water),
                       ('electricity_cost', electricity), ('water_cost', water),
                       ('water_sewer_cost', water)]:
        price = rate_lookup(db, kind) if kind.endswith('_cost') else None
        service = rate_lookup(db, kind + SERVICE) if include_service and kind.endswith('_cost') else None
        built[kind] = packets(rows, kind, now, price, service)
    return built


class Publisher:
    def __init__(self):
        import paho.mqtt.client as mqtt
        self.mqtt = mqtt
        self.node = os.getenv('BPU_NODE_ID','bpu_utility_monitor')
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', self.node):
            raise ValueError('BPU_NODE_ID must only use letters, numbers, underscores or hyphens')
        self.prefix = os.getenv('MQTT_DISCOVERY_PREFIX','homeassistant').strip('/')
        self.base = self.node
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.node)
        user = os.getenv('MQTT_USERNAME','')
        if user:
            self.client.username_pw_set(user, os.getenv('MQTT_PASSWORD',''))
        if os.getenv('MQTT_TLS','false').lower() in ('1','true','yes'):
            self.client.tls_set(ca_certs=os.getenv('MQTT_CA_FILE') or None)
        self.client.will_set(self.base+'/availability','offline', qos=1, retain=True)
        self.history_sent = {}
        self.connection_generation = 0
        def on_connect(client, userdata, flags, reason_code, properties):
            if not reason_code.is_failure:
                self.connection_generation += 1
        self.client.on_connect = on_connect
        self.client.reconnect_delay_set(1, 60)
        self.client.connect_async(os.environ['MQTT_HOST'], int(os.getenv('MQTT_PORT','1883')), 60)
        self.client.loop_start()

    def send(self, topic, payload):
        if not self.client.is_connected():
            return False
        message = self.client.publish(topic, payload, qos=1, retain=True)
        message.wait_for_publish(timeout=10)
        return message.is_published()

    def publish(self, summary, kind, unit):
        topic = f'{self.base}/{kind}/state'
        for field,(name, uom, device_class) in {**FIELDS, **(WATER_FIELDS if unit == 'CCF' else {})}.items():
            unique = f'{self.node}_{kind}_{field}'
            conf = {'name': name, 'unique_id': unique, 'default_entity_id': 'sensor.'+unique.lower().replace('-','_'),
                    'state_topic': topic, 'availability_topic': self.base+'/availability',
                    'value_template': '{{ value_json.'+field+' }}',
                    'device': {'identifiers':[self.node+'_'+kind], 'name':'BPU '+kind.title(), 'manufacturer':'Local BPU Utility Monitor'}}
            if uom:
                conf['unit_of_measurement'] = unit if uom == 'usage' else uom
            if device_class:
                conf['device_class'] = device_class
            if field in ('latest_interval_usage','latest_interval_gallons'):
                history='hourly_gallons' if field=='latest_interval_gallons' else 'hourly_usage'
                conf['json_attributes_topic']=topic
                conf['json_attributes_template']='{{ {"hourly_readings": value_json.'+history+'} | tojson }}'
            # Interval and day snapshots are not cumulative energy counters.
            if not self.send(f'{self.prefix}/sensor/{unique}/config', json.dumps(conf)):
                return False
        if kind == 'electricity' and unit == 'kWh':
            # The database's deduplicated running sum supports downward revisions.
            # HA's total class handles these as corrections, not meter resets.
            # This is sync-time accounting, NOT historical timestamp import.
            unique = f'{self.node}_electricity_grid_consumption'
            conf = {
                'name': 'Grid Consumption',
                'unique_id': unique,
                'default_entity_id': 'sensor.'+unique.lower().replace('-','_'),
                'state_topic': topic,
                'availability_topic': self.base+'/availability',
                'value_template': '{{ value_json.imported_total }}',
                'device_class': 'energy',
                'state_class': 'total',
                'unit_of_measurement': 'kWh',
                'device': {'identifiers':[self.node+'_electricity'], 'name':'BPU Electricity', 'manufacturer':'Local BPU Utility Monitor'},
            }
            if not self.send(f'{self.prefix}/sensor/{unique}/config', json.dumps(conf)):
                return False
        if kind == 'water' and unit == 'CCF':
            # BPU water reports are in CCF. The Energy dashboard accepts US gallons.
            # Use the cumulative deduplicated converted history, never the daily snapshot.
            # Publishing from the CCF source only avoids double-counting alternate units.
            unique = f'{self.node}_water_consumption'
            conf = {
                'name': 'Consumption',
                'unique_id': unique,
                'default_entity_id': 'sensor.'+unique.lower().replace('-','_'),
                'state_topic': topic,
                'availability_topic': self.base+'/availability',
                'value_template': '{{ value_json.imported_total_gallons }}',
                'device_class': 'water',
                'state_class': 'total',
                'unit_of_measurement': 'gal',
                'device': {'identifiers':[self.node+'_water'], 'name':'BPU Water', 'manufacturer':'Local BPU Utility Monitor'},
            }
            if not self.send(f'{self.prefix}/sensor/{unique}/config', json.dumps(conf)):
                return False
        if not self.send(topic, json.dumps(summary)):
            return False
        return self.send(self.base+'/availability','online')

    def publish_history(self, db, now=None, built=None):
        """Replay complete monthly snapshots on reconnect; otherwise changed months only."""
        generation = self.connection_generation
        built = built if built is not None else history_packets(db, now)
        for kind, kind_packets in built.items():
            for suffix, payload in kind_packets.items():
                digest = hashlib.sha256(payload.encode()).hexdigest()
                if self.history_sent.get(suffix) == (generation, digest):
                    continue
                if not self.send(f'{self.base}/history/v1/{suffix}', payload):
                    return False
                self.history_sent[suffix] = (generation, digest)
        return True

    def publish_rates(self, data):
        topic=f'{self.base}/rates/state'
        fields = [
            ('electricity_price','Electricity','Current Price','USD/kWh','electricity'),
            ('electricity_base','Electricity','Base Price','USD/kWh','electricity'),
            ('electricity_fac','Electricity','Fuel Adjustment','USD/kWh','electricity'),
            ('electricity_service','Electricity','Monthly Service Charge','USD','electricity'),
            ('water_price','Water','Current Price','USD/gal','water'),
            ('sewer_price','Water','Wastewater Price','USD/gal','water'),
            ('water_sewer_price','Water','Water and Wastewater Price','USD/gal','water'),
            ('water_ccf','Water','Price per CCF','USD/CCF','water'),
            ('sewer_ccf','Water','Wastewater per CCF','USD/CCF','water'),
            ('water_service','Water','Monthly Service Charge','USD','water'),
            ('sewer_service','Water','Monthly Wastewater Service Charge','USD','water'),
            ('fac_effective','Rates','FAC Effective Date',None,'rates'),
            ('fac_statement','Rates','FAC Statement',None,'rates'),
            ('rate_status','Rates','Update Status',None,'rates'),
        ]
        for field,device,name,uom,kind in fields:
            unique=f'{self.node}_{field}'
            conf={'name':name,'unique_id':unique,'default_entity_id':'sensor.'+unique.lower().replace('-','_'),
                'state_topic':topic,'availability_topic':self.base+'/availability',
                'value_template':'{{ value_json.'+field+' }}',
                'device':{'identifiers':[self.node+'_'+kind],'name':'BPU '+device,'manufacturer':'Local BPU Utility Monitor'}}
            if uom:conf['unit_of_measurement']=uom
            # Compound price units must not be advertised as monetary totals.
            if field=='fac_effective':conf['device_class']='date'
            if field=='rate_status':conf['json_attributes_topic']=topic
            if not self.send(f'{self.prefix}/sensor/{unique}/config',json.dumps(conf)):return False
        if not self.send(topic,json.dumps(data)):return False
        return self.send(self.base+'/availability','online')

    def publish_portal_status(self, data):
        topic=f'{self.base}/portal/status'
        for field,name,device_class in [('status','Sync Status',None),('last_attempt','Last Sync Attempt','timestamp'),('last_success','Last Successful Sync','timestamp')]:
            unique=f'{self.node}_portal_{field}'
            payload={'name':name,'unique_id':unique,'default_entity_id':'sensor.'+unique.lower().replace('-','_'),'state_topic':topic,
                     'value_template':'{{ value_json.get("'+field+'") }}',
                     'availability_topic':self.base+'/availability',
                     'device':{'identifiers':[self.node+'_portal'],'name':'BPU Portal','manufacturer':'Local BPU Utility Monitor'}}
            if device_class: payload['device_class']=device_class
            if field=='status': payload['json_attributes_topic']=topic
            if not self.send(f'{self.prefix}/sensor/{unique}/config',json.dumps(payload)): return False
        if not self.send(topic,json.dumps(data)): return False
        return self.send(self.base+'/availability','online')

    def close(self):
        try: self.send(self.base+'/availability','offline')
        finally:
            self.client.disconnect()
            self.client.loop_stop()


def main(stop_event=None):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    data_dir = Path(os.getenv('BPU_DATA_DIR','/data'))
    inbox = Path(os.getenv('BPU_INBOX_DIR','/inbox'))
    data_dir.mkdir(parents=True, exist_ok=True)
    inbox.mkdir(parents=True, exist_ok=True)
    db = connect(data_dir/'bpu.sqlite3')
    publisher = Publisher() if os.getenv('MQTT_HOST') else None
    from ha_stats import StatisticsWriter
    stats_writer = StatisticsWriter()
    if not stats_writer.ready:
        LOG.warning('Home Assistant API not available; the Energy dashboard will only get readings at import time')
    rejected = {}
    try:
        while stop_event is None or not stop_event.is_set():
            for path in sorted(inbox.iterdir(), key=lambda x: x.stat().st_mtime):
                if not path.is_file() or path.suffix.lower() not in ('.pdf','.csv'): continue
                signature = None
                try:
                    signature = (path.stat().st_size, path.stat().st_mtime_ns)
                    if rejected.get(path) == signature: continue
                    count = import_file(db, path)
                    if count: LOG.info('Imported %s interval rows', count)
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    rejected[path] = signature
                    LOG.warning('Report not imported: %s', type(exc).__name__)
            prices = None
            try:
                from rates import price_summary
                from history import remember_rates
                prices = price_summary(data_dir/'rates.json')
                remember_rates(db, prices)
            except (OSError,ValueError,TypeError,RuntimeError,sqlite3.Error):
                LOG.warning('Rate history snapshot skipped; will retry next scan')
            built = None
            try:
                built = history_packets(db)
            except (OSError, ValueError, TypeError, RuntimeError, OverflowError, sqlite3.Error):
                LOG.warning('Hourly history could not be built; will retry next scan')
            if built is not None and stats_writer.ready:
                try:
                    stats_writer.write(built)
                except Exception as exc:
                    LOG.warning('Energy dashboard statistics not written (%s); will retry next scan', type(exc).__name__)
            if publisher and publisher.client.is_connected():
                # Publish prices before consumption updates so new increments can be priced.
                try:
                    if prices is not None: publisher.publish_rates(prices)
                except (OSError,ValueError,TypeError,RuntimeError):
                    LOG.warning('MQTT price publish failed; will retry next scan')
                for kind,unit in [('electricity','kWh'),('water','CCF'),('water_gallons','gal')]:
                    summary = summarize(db, unit)
                    if summary:
                        try: publisher.publish(summary,kind,unit)
                        except (RuntimeError, OSError, ValueError): LOG.warning('MQTT publish failed; will retry next scan')
                try:
                    if built is not None: publisher.publish_history(db, built=built)
                except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
                    LOG.warning('Hourly statistics publish failed; will retry next scan')
                try:
                    portal_status=json.loads((data_dir/'portal-status.json').read_text())
                    if portal_status.get('status') in ('running','ok','error','login_required'):
                        publisher.publish_portal_status(portal_status)
                except (OSError,ValueError,TypeError,RuntimeError): pass
            interval=max(10,int(os.getenv('SCAN_SECONDS','60')))
            if stop_event is None: time.sleep(interval)
            else: stop_event.wait(interval)
    except KeyboardInterrupt: pass
    finally:
        if publisher: publisher.close()
        db.close()

if __name__ == '__main__': main()
