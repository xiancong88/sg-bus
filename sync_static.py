"""Sync LTA static bus data (stops, services, routes) into Neon. Part of daily.py.

Usage (standalone):
    DATABASE_URL=postgresql://... LTA_API_KEY=... python sync_static.py

All three datasets are fetched first, then swapped in within one transaction,
so readers always see a complete, consistent snapshot.
"""
from __future__ import annotations

import os
import sys
from datetime import time
from pathlib import Path

import psycopg
from psycopg import sql

from lta import LTADataMall

SCHEMA = Path(__file__).with_name("schema.sql")
# Refuse to replace a table when the new pull is much smaller than what's stored
# (e.g. a partial API outage) rather than wiping good data.
MIN_RATIO = 0.9


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _hhmm(value) -> time | None:
    """'0530' -> 05:30, '2400' -> 00:00, '-' or blank -> None."""
    try:
        return time(int(value[:2]) % 24, int(value[2:4])) if len(value) == 4 else None
    except (TypeError, ValueError):
        return None


def stop_rows(records: list) -> list[tuple]:
    return [
        (
            r["BusStopCode"],
            r.get("RoadName"),
            r.get("Description"),
            _float(r.get("Latitude")),
            _float(r.get("Longitude")),
        )
        for r in records
    ]


def service_rows(records: list) -> list[tuple]:
    return [
        (
            r["ServiceNo"],
            int(r["Direction"]),
            r.get("Operator"),
            r.get("Category"),
            r.get("OriginCode"),
            r.get("DestinationCode"),
            r.get("AM_Peak_Freq"),
            r.get("AM_Offpeak_Freq"),
            r.get("PM_Peak_Freq"),
            r.get("PM_Offpeak_Freq"),
            r.get("LoopDesc") or None,
        )
        for r in records
    ]


def route_rows(records: list) -> list[tuple]:
    return [
        (
            r["ServiceNo"],
            int(r["Direction"]),
            int(r["StopSequence"]),
            r.get("Operator"),
            r.get("BusStopCode"),
            _float(r.get("Distance")),
            _hhmm(r.get("WD_FirstBus")),
            _hhmm(r.get("WD_LastBus")),
            _hhmm(r.get("SAT_FirstBus")),
            _hhmm(r.get("SAT_LastBus")),
            _hhmm(r.get("SUN_FirstBus")),
            _hhmm(r.get("SUN_LastBus")),
        )
        for r in records
    ]


# (table, columns in row-builder order, primary key columns, fetch, row builder)
# The primary keys are our assumption about LTA's data, not documented by LTA;
# dedupe() reports conflicting duplicates, which would mean an assumption is wrong.
DATASETS = [
    (
        "bus_stops",
        ["bus_stop_code", "road_name", "description", "latitude", "longitude"],
        ["bus_stop_code"],
        LTADataMall.get_bus_stops,
        stop_rows,
    ),
    (
        "bus_services",
        ["service_no", "direction", "operator", "category", "origin_code", "destination_code",
         "am_peak_freq", "am_offpeak_freq", "pm_peak_freq", "pm_offpeak_freq", "loop_desc"],
        ["service_no", "direction"],
        LTADataMall.get_bus_services,
        service_rows,
    ),
    (
        "bus_routes",
        ["service_no", "direction", "stop_sequence", "operator", "bus_stop_code", "distance_km",
         "wd_first_bus", "wd_last_bus", "sat_first_bus", "sat_last_bus", "sun_first_bus", "sun_last_bus"],
        ["service_no", "direction", "stop_sequence"],
        LTADataMall.get_bus_routes,
        route_rows,
    ),
]


def key_indexes(table: str, columns: list[str], pk: list[str]) -> list[int]:
    """Positions of the primary key columns within each row."""
    if missing := [c for c in pk if c not in columns]:
        raise ValueError(f"{table}: primary key columns {missing} not in its column list")
    return [columns.index(c) for c in pk]


def dedupe(rows: list[tuple], key_idx: list[int]) -> list[tuple]:
    """Keep the last row per primary key so one duplicate can't fail the load."""
    unique: dict[tuple, tuple] = {}
    conflicts = []
    for row in rows:
        key = tuple(row[i] for i in key_idx)
        if key in unique and unique[key] != row:
            conflicts.append(key)
        unique[key] = row

    if dropped := len(rows) - len(unique):
        print(f"  dropped {dropped} duplicate rows, {len(conflicts)} with differing values")
        for key in list(dict.fromkeys(conflicts))[:5]:
            print(f"    conflicting key: {key}")
    return list(unique.values())


def check_primary_key(cur: psycopg.Cursor, table: str, pk: list[str]) -> None:
    """Make sure DATASETS agrees with the primary key actually defined in the database."""
    actual = [
        name
        for (name,) in cur.execute(
            """
            SELECT a.attname
            FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
            WHERE i.indrelid = %s::regclass AND i.indisprimary
            """,
            (table,),
        )
    ]
    if set(actual) != set(pk):
        raise RuntimeError(f"{table}: script dedupes on {pk} but the table's primary key is {actual}")


def replace_table(cur: psycopg.Cursor, table: str, columns: list[str], rows: list[tuple]) -> None:
    ident = sql.Identifier(table)
    existing = cur.execute(sql.SQL("SELECT count(*) FROM {}").format(ident)).fetchone()[0]
    if len(rows) < existing * MIN_RATIO:
        raise RuntimeError(f"{table}: got {len(rows)} rows but {existing} are stored; refusing to replace")

    cur.execute(sql.SQL("DELETE FROM {}").format(ident))
    copy_stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(ident, sql.SQL(", ").join(map(sql.Identifier, columns)))
    with cur.copy(copy_stmt) as copy:
        for row in rows:
            copy.write_row(row)


def fetch_all(client: LTADataMall) -> list[tuple[str, list[str], list[str], list[tuple]]]:
    """Fetch every dataset from LTA. Done before connecting to Neon, so its compute isn't
    kept awake while we wait on the API."""
    # Validate config before spending any API calls
    key_idx = {table: key_indexes(table, columns, pk) for table, columns, pk, _, _ in DATASETS}
    fetched = []
    for table, columns, pk, fetch, to_rows in DATASETS:
        print(f"Fetching {table}...")
        rows = dedupe(to_rows(fetch(client)), key_idx[table])
        print(f"  {len(rows)} rows")
        fetched.append((table, columns, pk, rows))
    return fetched


def write_all(conn: psycopg.Connection, fetched) -> None:
    """Swap in all datasets in one transaction, so readers always see a consistent set."""
    with conn.transaction(), conn.cursor() as cur:
        for table, columns, pk, rows in fetched:
            check_primary_key(cur, table, pk)
            replace_table(cur, table, columns, rows)


def main() -> None:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL to your Neon connection string")
    fetched = fetch_all(LTADataMall())
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text())
        write_all(conn, fetched)
    print("Done")


if __name__ == "__main__":
    main()
