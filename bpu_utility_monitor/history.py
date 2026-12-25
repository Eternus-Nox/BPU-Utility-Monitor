"""Build timestamped, replayable statistics packets for Home Assistant."""
from __future__ import annotations

import calendar
import datetime as dt
import json
import logging
from collections import defaultdict
from bisect import bisect_right
from decimal import Decimal
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
LOG = logging.getLogger("bpu.history")
HOUR = dt.timedelta(hours=1)


def utc_hour(stamp):
    """An unqualified local time can be ambiguous at the fall DST transition."""
    if "T" not in stamp:
        return None
    local = dt.datetime.fromisoformat(stamp)
    if local.tzinfo or local.minute or local.second or local.microsecond:
        return None
    possibilities = {
        aware.astimezone(dt.UTC)
        for fold in (0, 1)
        if (aware := local.replace(tzinfo=TZ, fold=fold))
        .astimezone(dt.UTC).astimezone(TZ).replace(tzinfo=None) == local
    }
    return next(iter(possibilities)) if len(possibilities) == 1 else None


COST_KINDS = ("electricity_cost", "water_cost", "water_sewer_cost")
SERVICE = ":service"   # observed_rates kind suffix for the monthly fixed charge


def remember_rates(db, prices, now=None):
    """Remember the most recently observed public rate for each local calendar day."""
    today = (now or dt.datetime.now(TZ)).astimezone(TZ).date().isoformat()
    prices_by_kind = {
        "electricity_cost": Decimal(str(prices["electricity_price"])),
        "water_cost": Decimal(str(prices["water_ccf"])),
        "water_sewer_cost": Decimal(str(prices["water_ccf"])) + Decimal(str(prices["sewer_ccf"])),
    }
    # Monthly fixed (service) charges, remembered the same way, for bill-like cost totals.
    services = {
        "electricity_cost": prices.get("electricity_service"),
        "water_cost": prices.get("water_service"),
        "water_sewer_cost": (None if prices.get("water_service") is None or prices.get("sewer_service") is None
                             else Decimal(str(prices["water_service"])) + Decimal(str(prices["sewer_service"]))),
    }
    for kind, monthly in services.items():
        if monthly is not None:
            prices_by_kind[kind + SERVICE] = Decimal(str(monthly))
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS observed_rates (
            day TEXT NOT NULL, kind TEXT NOT NULL, rate TEXT NOT NULL,
            PRIMARY KEY(day, kind))""")
        for kind, rate in prices_by_kind.items():
            if not rate.is_finite() or rate < 0:
                continue
            db.execute("""INSERT INTO observed_rates VALUES(?,?,?)
                ON CONFLICT(day, kind) DO UPDATE SET rate=excluded.rate
                WHERE rate != excluded.rate""", (today, kind, str(rate)))


def rate_lookup(db, kind):
    """Use the last observed tariff on/before the interval; never price older data."""
    try:
        rows = db.execute("SELECT day,rate FROM observed_rates WHERE kind=? ORDER BY day", (kind,)).fetchall()
    except Exception as exc:
        # The app can still import usage when rate tracking has not started.
        import sqlite3
        if isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc):
            return lambda day: None
        raise
    days = [row[0] for row in rows]
    rates = [Decimal(row[1]) for row in rows]
    # Rate tracking starts after the first readings were stored. Published rates and
    # the FAC are set per month, so the first observed rate also covers the earlier
    # days of that same month. Older months stay unpriced rather than guessed.
    first_month = days[0][:7] if days else None
    def lookup(day):
        i = bisect_right(days, day) - 1
        if i >= 0:
            return rates[i]
        return rates[0] if first_month and day[:7] == first_month else None
    return lookup


def packets(rows, kind, now=None, price=None, service=None):
    """Complete monthly snapshots, with cumulative sums over the stored hourly data.

    Daily records are intentionally excluded. A Report correction changes the
    cumulative sum of later hours; all affected months are therefore republished.
    """
    if kind not in ("electricity", "water", *COST_KINDS):
        raise ValueError("Unknown utility")
    now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    cutoff = now.replace(minute=0, second=0, microsecond=0)
    cost = kind in COST_KINDS
    if cost and price is None:
        raise ValueError("Missing observed tariff")
    unit = "USD" if cost else ("kWh" if kind == "electricity" else "gal")
    multiplier = Decimal(748 if kind == "water" else 1)
    points = {}
    skipped = 0
    for row in rows:
        stamp = row["stamp"]
        if "T" not in stamp:
            continue
        moment = utc_hour(stamp)
        if moment is None:
            skipped += 1
            continue
        # A completed interval has an end no later than the current hour.
        if moment >= cutoff:
            continue
        rate = price(stamp[:10]) if cost else multiplier
        if rate is None:
            continue
        value = Decimal(row["usage"]) * rate
        if cost and service is not None:
            # Spread the monthly fixed charge evenly over the hours of that month.
            monthly = service(stamp[:10])
            if monthly:
                year, month = int(stamp[:4]), int(stamp[5:7])
                days_in_month = calendar.monthrange(year, month)[1]
                value += monthly / Decimal(days_in_month * 24)
        if not value.is_finite() or value < 0:
            raise ValueError("Invalid hourly reading")
        if moment in points:
            raise ValueError("Duplicate historical hour")
        points[moment] = value
    if skipped:
        LOG.warning("Skipped %s ambiguous or invalid local hourly times", skipped)
    if not points:
        return {}
    months = defaultdict(list)
    total = Decimal(0)
    def emit(moment, value):
        months[moment.strftime("%Y-%m")].append([
            moment.isoformat(timespec="seconds"), float(round(value, 8)),
            float(round(total, 8)),
        ])
    # Each run of actual readings has a boundary at the previous hour. This
    # zero-increment accounting anchor is not an estimate of missing usage.
    # Keeping boundaries before every gap also makes earlier backfill safe.
    previous = None
    for moment, value in sorted(points.items()):
        if previous is None or moment - previous > HOUR:
            emit(moment - HOUR, Decimal(0))
        total += value
        emit(moment, value)
        previous = moment
    return {
        f"{kind}/{month}": json.dumps({
            "version": 1, "kind": kind, "month": month, "unit": unit,
            "rows": values,
        }, separators=(",", ":"), allow_nan=False)
        for month, values in sorted(months.items())
    }
