"""Pack finished service days from the poller's local store into Neon, then prune locally.

Runs as part of daily.py; can also be run alone:
    DATABASE_URL=... python pack_arrivals.py

Each finished day becomes one daily_arrivals row per stop, service, visit and destination, plus the
periods the poller was running (poller_coverage), in one transaction per day. Already
packed days are skipped, so it's safe to rerun.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

import local_store

SG = ZoneInfo("Asia/Singapore")
SCHEMA = Path(__file__).with_name("schema.sql")
DAY = 24 * 3600

# Day D's service runs until its cutoff on D+1 (by noon at the latest, see
# service_day_cutoffs), so it's safely finished two days later
FINISHED_AFTER_DAYS = 2
DEFAULT_CUTOFF_MIN = 180  # for stop/services missing from bus_routes
UNIT_SECONDS = 4  # daily_arrivals.arrival_offsets resolution
MAX_OFFSET = 32767  # smallint
COVERAGE_GAP = 300  # seconds; the tracker's MAX_GAP
MAX_FAILED_SHARE = 0.1  # cycles with more failed requests than this don't count as coverage
KEEP_LOCAL_DAYS = 14  # packed detail kept on the poller's machine for checking
KEEP_SNAPSHOT_DAYS = 7


def sg_midnight(d: date) -> float:
    return datetime(d.year, d.month, d.day, tzinfo=SG).timestamp()


def service_date_of(ts: float, cutoff_min: int) -> date:
    local = datetime.fromtimestamp(ts, SG)
    before_cutoff = local.hour * 60 + local.minute < cutoff_min
    return local.date() - timedelta(days=1) if before_cutoff else local.date()


def pack_events(rows, day: date, cutoffs: dict[tuple[str, str], int]) -> list[tuple]:
    """daily_arrivals rows for service date `day`.

    `rows` are (stop, service, destination, visit, last_eta, last_seen_at, gone_at, monitored) of
    arrivals, from a range wide enough to include all of the day's service. Buses without
    live GPS are kept apart: a bus was due, but its time is only the timetable's.
    """
    midnight = sg_midnight(day)
    groups: dict[tuple, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for stop, service, destination, visit, eta, seen, gone, monitored in rows:
        if monitored:
            estimate = min(max(eta, seen), gone)  # LTA's last prediction, clamped to when it must have passed
        else:
            # The scheduled time. LTA drops it from the list over a minute later whatever the
            # bus does, so when that was says nothing
            estimate = eta
        if service_date_of(estimate, cutoffs.get((stop, service), DEFAULT_CUTOFF_MIN)) != day:
            continue
        offset = round((estimate - midnight) / UNIT_SECONDS)
        if 0 <= offset <= MAX_OFFSET:  # always true with cutoffs capped at noon
            groups[(stop, service, visit or 1, day, destination or "")][0 if monitored else 1].append(offset)
    # A set, as a scheduled bus that's missing from one response is recorded again
    return [(*key, sorted(gps), sorted(set(no_gps)) or None) for key, (gps, no_gps) in groups.items()]


def coverage_runs(cycles) -> list[tuple[float, float, str | None]]:
    """Periods of continuous polling from (ended_at, ok, failed, stop_codes) cycles.

    A run goes from its first good cycle to its last. Cycles where too many requests failed
    don't count, but like the tracker a run carries on across up to COVERAGE_GAP without a
    good one. A cycle where nothing succeeded, which is also how the poller logs an API
    outage, always ends the run: arrivals during it were lost.
    """
    by_codes: dict[str | None, list[tuple[float, int, int]]] = defaultdict(list)
    for ended_at, ok, failed, codes in cycles:
        by_codes[codes].append((ended_at, ok, failed))
    runs = []
    for codes, group in by_codes.items():
        start = prev = None
        for t, ok, failed in sorted(group):
            lost = failed and not ok
            if start is not None and (lost or t - prev > COVERAGE_GAP):
                runs.append((start, prev, codes))
                start = None
            if failed <= MAX_FAILED_SHARE * (ok + failed):
                start = t if start is None else start
                prev = t
        if start is not None:
            runs.append((start, prev, codes))
    return runs


def clip_runs(runs, start: float, end: float) -> list[tuple[float, float, str | None]]:
    return [(max(a, start), min(b, end), codes) for a, b, codes in runs if a < end and b > start]


def upload_coverage(cur: psycopg.Cursor, runs) -> None:
    """Add runs to poller_coverage, extending an existing period they overlap rather than adding a row."""
    for start, end, codes in runs:
        params = {
            "s": datetime.fromtimestamp(start, timezone.utc),
            "e": datetime.fromtimestamp(end, timezone.utc),
            "c": codes.split(",") if codes else None,
        }
        merged = cur.execute(
            """
            UPDATE poller_coverage
            SET covered_from = least(covered_from, %(s)s), covered_to = greatest(covered_to, %(e)s)
            WHERE stop_codes IS NOT DISTINCT FROM %(c)s::text[]
              AND covered_from <= %(e)s AND covered_to >= %(s)s
            RETURNING 1
            """,
            params,
        ).fetchone()
        if not merged:
            cur.execute("INSERT INTO poller_coverage VALUES (%(s)s, %(e)s, %(c)s::text[])", params)


def pack_day(neon: psycopg.Connection, local: sqlite3.Connection, day: date, cutoffs) -> tuple[int, int]:
    midnight = sg_midnight(day)
    events = local.execute(
        "SELECT bus_stop_code, service_no, destination_code, visit_number, last_eta, last_seen_at, gone_at, monitored"
        " FROM arrival_events WHERE gone_at >= ? AND gone_at < ?",
        (midnight, midnight + 2 * DAY),
    ).fetchall()
    rows = pack_events(events, day, cutoffs)
    # Coverage tells typical_wait that no arrivals means no bus, so it must never run ahead
    # of the arrivals: tomorrow morning's belong to tomorrow's service, which isn't packed
    # yet. Up to midnight everything is in. The next day's upload starts there and
    # upload_coverage joins the two; the margin shows whether polling ran on across it.
    end = midnight + DAY
    cycles = local.execute(
        "SELECT ended_at, stops_ok, stops_failed, stop_codes FROM poller_cycles WHERE ended_at >= ? AND ended_at <= ?",
        (midnight - COVERAGE_GAP, end + COVERAGE_GAP),
    ).fetchall()
    arrivals = sum(len(gps) for *_, gps, _ in rows)
    with neon.transaction(), neon.cursor() as cur:
        with cur.copy(
            "COPY daily_arrivals (bus_stop_code, service_no, visit_number, service_date, destination_code,"
            " arrival_offsets, unmonitored_offsets) FROM STDIN"
        ) as copy:
            for row in rows:
                copy.write_row(row)
        upload_coverage(cur, clip_runs(coverage_runs(cycles), midnight, end))
        cur.execute("INSERT INTO packed_days (service_date, rows_packed, arrivals) VALUES (%s, %s, %s)",
                    (day, len(rows), arrivals))
    return len(rows), arrivals


def pack(neon: psycopg.Connection, local: sqlite3.Connection, today: date | None = None) -> None:
    """Pack every finished, unpacked day the local store has data for, then prune it."""
    today = today or datetime.now(SG).date()
    first = local.execute(
        "SELECT min(t) FROM (SELECT min(gone_at) t FROM arrival_events UNION ALL SELECT min(ended_at) FROM poller_cycles)"
    ).fetchone()[0]
    if first is None:
        print("Nothing to pack yet")
        return
    # Early-morning arrivals on the first day belong to the day before's service
    day = datetime.fromtimestamp(first, SG).date() - timedelta(days=1)
    last_finished = today - timedelta(days=FINISHED_AFTER_DAYS)
    packed = {d for (d,) in neon.execute("SELECT service_date FROM packed_days WHERE service_date >= %s", (day,))}
    cutoffs = {(s, svc): c for s, svc, c in neon.execute("SELECT bus_stop_code, service_no, cutoff_min FROM service_day_cutoffs")}

    while day <= last_finished:
        if day not in packed:
            rows, arrivals = pack_day(neon, local, day, cutoffs)
            print(f"Packed {day}: {arrivals:,} arrivals in {rows:,} rows")
        day += timedelta(days=1)

    # Prune detail that is both packed and older than KEEP_LOCAL_DAYS. Every arrival up to
    # the end of the last finished calendar day belongs to a packed service day.
    now = time.time()
    detail_before = min(sg_midnight(last_finished + timedelta(days=1)), now - KEEP_LOCAL_DAYS * DAY)
    events, cycles, snaps = local_store.prune(local, detail_before, now - KEEP_SNAPSHOT_DAYS * DAY)
    print(f"Pruned locally: {events:,} arrivals, {cycles:,} cycles, {snaps:,} snapshots")


def main() -> None:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL to your Neon connection string")
    with psycopg.connect(database_url, autocommit=True) as neon:
        neon.execute(SCHEMA.read_text())
        pack(neon, local_store.connect())


if __name__ == "__main__":
    main()
