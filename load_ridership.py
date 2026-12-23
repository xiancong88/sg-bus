"""Load LTA's monthly passenger volume by bus stop, used by the poller to poll busy stops more often.

Usage:
    python load_ridership.py                        # latest month from the DataMall API
    python load_ridership.py --month 202609         # a specific month (the API keeps the last three)
    python load_ridership.py --file transport_node_bus_202609.zip   # a file you downloaded (.zip or .csv)

LTA publishes the previous month's data by the 10th. Safe to run daily alongside
sync_static.py: it does nothing if that month is already loaded or not published yet.
Only the latest month is kept.
"""
from __future__ import annotations

import argparse
import calendar
import csv
import io
import os
import sys
import zipfile
from collections import defaultdict
from datetime import date
from pathlib import Path

import psycopg
import requests

from lta import LTADataMall
from sync_static import SCHEMA, replace_table

DAY_TYPES = ("WEEKDAY", "WEEKENDS/HOLIDAY")
COLUMNS = ["day_type", "hour", "bus_stop_code", "year_month", "tap_in", "tap_out", "days"]


def read_volume(data: bytes) -> list[dict]:
    """Rows from LTA's file, given either the zip it's delivered in or the CSV inside."""
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            (name,) = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            data = zf.read(name)
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))


def day_counts(year_month: str, holidays: set[date]) -> dict[str, int]:
    """How many weekdays and weekend/holiday days the month had, to turn totals into per-day averages."""
    year, month = map(int, year_month.split("-"))
    counts = dict.fromkeys(DAY_TYPES, 0)
    for day in range(1, calendar.monthrange(year, month)[1] + 1):
        d = date(year, month, day)
        counts["WEEKDAY" if d.weekday() < 5 and d not in holidays else "WEEKENDS/HOLIDAY"] += 1
    return counts


def to_rows(records: list[dict], holidays: set[date]) -> tuple[str, list[tuple]]:
    months = {r["YEAR_MONTH"] for r in records}
    if len(months) != 1:
        raise ValueError(f"expected one month in the file, got {sorted(months)}")
    (year_month,) = months
    days = day_counts(year_month, holidays)

    totals: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    skipped = 0
    for r in records:
        if not r["TIME_PER_HOUR"] or r["PT_TYPE"] != "BUS":
            skipped += 1  # a handful of LTA's rows have no hour
            continue
        if r["DAY_TYPE"] not in DAY_TYPES:
            raise ValueError(f"unexpected DAY_TYPE {r['DAY_TYPE']!r}")
        key = (r["DAY_TYPE"], int(r["TIME_PER_HOUR"]), r["PT_CODE"])
        totals[key][0] += int(r["TOTAL_TAP_IN_VOLUME"])
        totals[key][1] += int(r["TOTAL_TAP_OUT_VOLUME"])
    if skipped:
        print(f"  skipped {skipped} rows with no hour")
    rows = [(dt, hour, stop, year_month, tin, tout, days[dt]) for (dt, hour, stop), (tin, tout) in totals.items()]
    return year_month, rows


def previous_month(today: date) -> str:
    first = today.replace(day=1)
    return f"{first.year - (first.month == 1)}{(first.month - 2) % 12 + 1:02d}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--month", help="YYYYMM to fetch from the API (default: last month)")
    parser.add_argument("--file", type=Path, help="load this downloaded .zip or .csv instead of calling the API")
    args = parser.parse_args()

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL to your Neon connection string")
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text())
        load(conn, month=args.month, file=args.file)
    print("Done")


def load(conn: psycopg.Connection, month: str | None = None, file: Path | None = None,
         client: LTADataMall | None = None) -> None:
    """Load a month's ridership into bus_stop_ridership, if it's new. Part of daily.py."""
    if file:
        data = file.read_bytes()
    else:
        month = month or previous_month(date.today())
        loaded = conn.execute("SELECT max(year_month) FROM bus_stop_ridership").fetchone()[0]
        if loaded == f"{month[:4]}-{month[4:]}":
            print(f"Ridership for {loaded} already loaded")
            return
        # The API returns a short-lived download link rather than the data itself
        links = (client or LTADataMall()).get("PV/Bus", {"Date": month}).get("value") or []
        if not links or not links[0].get("Link"):
            print(f"Ridership for {month} not published yet (LTA publishes by the 10th)")
            return
        print(f"Downloading ridership for {month}...")
        response = requests.get(links[0]["Link"], timeout=300)
        response.raise_for_status()
        data = response.content

    holidays = {h for (h,) in conn.execute("SELECT holiday FROM public_holidays")}
    year_month, rows = to_rows(read_volume(data), holidays)
    print(f"  {year_month}: {len(rows):,} stop-hours across {len({r[2] for r in rows}):,} stops")
    with conn.transaction(), conn.cursor() as cur:
        replace_table(cur, "bus_stop_ridership", COLUMNS, rows)


if __name__ == "__main__":
    main()
