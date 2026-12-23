"""The poller's local SQLite store, on the same machine as the poller.

Everything that changes all day (arrivals, poll coverage, raw snapshots) lives here
rather than in Neon, so Neon's compute only wakes for the daily job (daily.py), which
packs finished days into Neon. It also caches the reference data the poller needs
(when each stop has service, ridership), refreshed by daily.py.

Timestamps are Unix epoch seconds.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import time
from pathlib import Path

DEFAULT_PATH = "data/poller.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS arrival_events (
    bus_stop_code    TEXT    NOT NULL,
    service_no       TEXT    NOT NULL,
    destination_code TEXT,
    visit_number     INTEGER,
    last_eta         REAL    NOT NULL,  -- LTA's final prediction before the bus disappeared
    last_seen_at     REAL    NOT NULL,  -- last poll that listed the bus
    gone_at          REAL    NOT NULL,  -- first poll that no longer listed it
    monitored        INTEGER NOT NULL   -- 1 if last_eta came from live GPS, not the timetable
);
CREATE INDEX IF NOT EXISTS arrival_events_gone_at ON arrival_events (gone_at);

-- One row per poller flush (about a minute), so packing can tell "no bus came" from
-- "the poller wasn't running"
CREATE TABLE IF NOT EXISTS poller_cycles (
    ended_at     REAL    NOT NULL,
    stops_ok     INTEGER NOT NULL,
    stops_failed INTEGER NOT NULL,
    stop_codes   TEXT  -- comma-separated for poller.py --stops; NULL for a normal run
);
CREATE INDEX IF NOT EXISTS poller_cycles_ended_at ON poller_cycles (ended_at);

-- Raw API rows, only with poller.py --raw
CREATE TABLE IF NOT EXISTS arrival_snapshots (
    polled_at         REAL NOT NULL,
    bus_stop_code     TEXT NOT NULL,
    service_no        TEXT NOT NULL,
    operator          TEXT,
    slot              INTEGER,
    estimated_arrival REAL,
    monitored         INTEGER,
    latitude          REAL,
    longitude         REAL,
    visit_number      INTEGER,
    origin_code       TEXT,
    destination_code  TEXT,
    load              TEXT,
    feature           TEXT,
    bus_type          TEXT
);
CREATE INDEX IF NOT EXISTS arrival_snapshots_polled_at ON arrival_snapshots (polled_at);

-- Reference data cached from Neon by daily.py. Times are minutes after midnight.
CREATE TABLE IF NOT EXISTS route_times (
    bus_stop_code TEXT NOT NULL,
    wd_first INTEGER, wd_last INTEGER,
    sat_first INTEGER, sat_last INTEGER,
    sun_first INTEGER, sun_last INTEGER
);
CREATE TABLE IF NOT EXISTS ridership (
    day_type        TEXT    NOT NULL,  -- LTA's 'WEEKDAY' or 'WEEKENDS/HOLIDAY'
    hour            INTEGER NOT NULL,
    bus_stop_code   TEXT    NOT NULL,
    tap_ins_per_day REAL    NOT NULL
);
"""


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(path or os.environ.get("LOCAL_DB") or DEFAULT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The poller writes while daily.py reads and prunes; WAL lets them overlap, and the
    # timeout waits out the other's write rather than failing
    conn = sqlite3.connect(path, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def _minutes(t: time | None) -> int | None:
    return None if t is None else t.hour * 60 + t.minute


def replace_caches(local: sqlite3.Connection, route_rows: list[tuple], ridership_rows: list[tuple]) -> None:
    """Swap in fresh reference data. An empty pull keeps the old cache rather than wiping it."""
    with local:  # one transaction
        if route_rows:
            local.execute("DELETE FROM route_times")
            local.executemany("INSERT INTO route_times VALUES (?, ?, ?, ?, ?, ?, ?)", route_rows)
        if ridership_rows:
            local.execute("DELETE FROM ridership")
            local.executemany("INSERT INTO ridership VALUES (?, ?, ?, ?)", ridership_rows)


def refresh_caches(local: sqlite3.Connection, neon) -> tuple[int, int]:
    """Copy the timetable and ridership the poller needs from Neon. Returns the row counts."""
    routes = [
        (stop, *map(_minutes, times))
        for stop, *times in neon.execute(
            "SELECT bus_stop_code, wd_first_bus, wd_last_bus, sat_first_bus, sat_last_bus,"
            " sun_first_bus, sun_last_bus FROM bus_routes"
        )
    ]
    ridership = neon.execute(
        "SELECT day_type, hour, bus_stop_code, tap_in::float / days FROM bus_stop_ridership"
    ).fetchall()
    replace_caches(local, routes, ridership)
    return len(routes), len(ridership)


def prune(local: sqlite3.Connection, detail_before: float, snapshots_before: float) -> tuple[int, int, int]:
    """Delete arrivals and cycles before `detail_before`, and snapshots before `snapshots_before`."""
    with local:
        events = local.execute("DELETE FROM arrival_events WHERE gone_at < ?", (detail_before,)).rowcount
        cycles = local.execute("DELETE FROM poller_cycles WHERE ended_at < ?", (detail_before,)).rowcount
        snaps = local.execute("DELETE FROM arrival_snapshots WHERE polled_at < ?", (snapshots_before,)).rowcount
    return events, cycles, snaps
