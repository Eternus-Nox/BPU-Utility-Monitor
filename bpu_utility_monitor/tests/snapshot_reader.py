"""Reads the monthly snapshots back, strictly. Only the tests use it."""
from __future__ import annotations

import datetime as dt
import json
import math
import re

KINDS = {"electricity": ("kWh", "electricity_grid", "BPU Electricity Hourly"),
         "water": ("gal", "water_consumption", "BPU Water Hourly"),
         "electricity_cost": ("USD", "electricity_cost", "BPU Electricity Estimated Hourly Cost"),
         "water_cost": ("USD", "water_cost", "BPU Water Estimated Hourly Cost"),
         "water_sewer_cost": ("USD", "water_sewer_cost", "BPU Water + Wastewater Estimated Hourly Cost")}
MAX_PAYLOAD = 128 * 1024


def decode(topic, payload, node, now=None):
    if not isinstance(payload, (str, bytes)) or not payload or len(payload) > MAX_PAYLOAD:
        raise ValueError("Invalid snapshot size")
    prefix = f"{node}/history/v1/"
    if not topic.startswith(prefix):
        raise ValueError("Unexpected topic")
    kind, _, month = topic[len(prefix):].partition("/")
    if kind not in KINDS or not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month):
        raise ValueError("Invalid history topic")
    data = json.loads(payload)
    if (not isinstance(data, dict) or data.get("version") != 1 or
            data.get("kind") != kind or data.get("month") != month or
            data.get("unit") != KINDS[kind][0]):
        raise ValueError("Invalid snapshot metadata")
    rows = data.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 744:
        raise ValueError("Invalid number of hourly records")
    cutoff = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).replace(minute=0,second=0,microsecond=0)
    last_time = None
    last_sum = None
    result = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("Invalid hourly record")
        stamp, value, total = row
        if not isinstance(stamp, str):
            raise ValueError("Invalid timestamp")
        moment = dt.datetime.fromisoformat(stamp)
        if (moment.utcoffset() != dt.timedelta(0) or moment.minute or moment.second or moment.microsecond
                or moment.strftime("%Y-%m") != month or moment >= cutoff
                or (last_time is not None and moment <= last_time)):
            raise ValueError("Invalid history time")
        if any(type(n) not in (float,int) or not math.isfinite(n) or n < 0 or n > 1e12
               for n in (value,total)):
            raise ValueError("Invalid usage")
        if total < value - 1e-7 or (last_sum is not None and
                not math.isclose(total - last_sum, value, abs_tol=1e-6, rel_tol=1e-8)):
            raise ValueError("Inconsistent cumulative usage")
        result.append({"start": moment, "state": float(value), "sum": float(total)})
        last_time, last_sum = moment, total
    return kind, result
