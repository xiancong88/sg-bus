"""Poll LTA BusArrival for every in-service stop and record inferred arrivals locally.

Usage:
    LTA_API_KEY=... python poller.py                          # all stops, following the timetable
    python poller.py --stops 11361,11369 --raw --interval 20  # just these stops, also keep raw rows
    python poller.py --dry-run                                # today's API call budget, no API calls

Everything is written to the local SQLite store (local_store.py); daily.py packs it into
Neon once a day, so the poller never touches Neon. The timetable and ridership come from
the local cache, which daily.py refreshes: run it once before the poller's first start.

Stops are polled from BUFFER_MINUTES before their first bus to BUFFER_MINUTES after
their last. How often depends on the stop's tap-ins that hour: every `fast` seconds at
busy stop-hours, `slow` at quiet ones, `normal` otherwise (see Intervals).
"""
from __future__ import annotations

import argparse
import logging
import random
import signal
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import local_store
from lta import LTADataMall, flatten_arrivals
from tracker import ArrivalTracker

SG = ZoneInfo("Asia/Singapore")
BUFFER_MINUTES = 30
FLUSH_SECONDS = 60  # how often results are written and a poller_cycles row is logged
TICK_SECONDS = 0.25  # scheduler resolution
# Public holidays run the Sunday timetable. We don't know them, so a holiday uses its
# weekday's window, which starts no later than Sunday's: it over-polls, it doesn't miss.
DAY_TYPES = ("wd", "sat", "sun")

# During API maintenance every stop returns an empty response, which would otherwise read
# as every listed bus having arrived. If, within one flush, at least this many stops (and
# this share of polls of stops that had buses listed) go empty, treat it as an outage and
# discard the arrivals those empties implied. At the end of the night stops empty out a
# few at a time, well under the share.
OUTAGE_MIN_STOPS = 50
OUTAGE_MIN_SHARE = 0.2

EVENT_COLUMNS = [
    "bus_stop_code", "service_no", "destination_code", "visit_number",
    "last_eta", "last_seen_at", "gone_at", "monitored",
]
SNAPSHOT_COLUMNS = [
    "polled_at", "bus_stop_code", "service_no", "operator", "slot", "estimated_arrival",
    "monitored", "latitude", "longitude", "visit_number", "origin_code", "destination_code",
    "load", "feature", "bus_type",
]
CYCLE_COLUMNS = ["ended_at", "stops_ok", "stops_failed", "stop_codes"]

log = logging.getLogger("poller")


def _local_value(value):
    """SQLite has no timestamp type; store datetimes as epoch seconds."""
    return value.timestamp() if isinstance(value, datetime) else value


# ---- Which stops to poll ----

# day type -> stop -> non-overlapping (start, end) spans in minutes after midnight
Windows = dict[str, dict[str, list[tuple[int, int]]]]


def day_type(d: date) -> str:
    return {5: "sat", 6: "sun"}.get(d.weekday(), "wd")


def _union(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping spans, keeping separate ones separate."""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def load_windows(local: sqlite3.Connection) -> Windows:
    """Per stop and day type, when any of its services run (first bus to last bus, plus buffer).

    Services are kept as separate spans rather than one earliest-to-latest window: a
    late-night short trip (e.g. first 00:03, last 00:52) mustn't stretch a stop's
    05:30-23:30 window across the whole night.
    """
    spans: dict[str, dict[str, list[tuple[int, int]]]] = {dt: {} for dt in DAY_TYPES}
    for stop, *minutes in local.execute(
        "SELECT bus_stop_code, wd_first, wd_last, sat_first, sat_last, sun_first, sun_last FROM route_times"
    ):
        for dt, first, last in zip(DAY_TYPES, minutes[0::2], minutes[1::2]):
            if first is None or last is None:
                continue  # service doesn't run on this day type
            start, end = first - BUFFER_MINUTES, last + BUFFER_MINUTES
            if last < first:
                end += 24 * 60  # last bus is after midnight
            spans[dt].setdefault(stop, []).append((start, end))
    return {dt: {stop: _union(s) for stop, s in by_stop.items()} for dt, by_stop in spans.items()}


def active_stops(windows: Windows, now: datetime) -> list[str]:
    """Stops with a service window covering `now` (Singapore time), including yesterday's past midnight."""
    minute = now.hour * 60 + now.minute
    today = windows[day_type(now.date())]
    yesterday = windows[day_type(now.date() - timedelta(days=1))]
    stops = {s for s, spans in today.items() if any(a <= minute <= b for a, b in spans)}
    stops |= {s for s, spans in yesterday.items() if any(a <= minute + 24 * 60 <= b for a, b in spans)}
    return sorted(stops)


# ---- How often to poll each stop ----

@dataclass
class Intervals:
    fast: int = 20
    normal: int = 60
    slow: int = 120
    # Tap-ins per hour on an average day. Tuned on Sep 2026 ridership and the real timetable
    # to keep weekdays under 6M calls while reaching the most riders: a finer rule (interval
    # proportional to 1/sqrt(tap-ins)) did under a second better on average staleness.
    fast_min_tap_ins: float = 85  # at or above which a stop is polled fast
    slow_max_tap_ins: float = 12  # below which it's polled slowly
    fixed: int | None = None  # poll every stop at this interval, ignoring ridership (--interval)


class Ridership:
    """Average tap-ins per stop, hour and day type, from the local ridership cache."""

    def __init__(self, rows: list[tuple[str, int, str, float]]):
        # LTA's day type, hour, stop -> tap-ins per day
        self.tap_ins = {(dt, hour, stop): taps for dt, hour, stop, taps in rows}
        self.stops = {stop for _, _, stop, _ in rows}

    @classmethod
    def load(cls, local: sqlite3.Connection) -> Ridership:
        return cls(local.execute("SELECT day_type, hour, bus_stop_code, tap_ins_per_day FROM ridership").fetchall())

    def interval(self, stop: str, now: datetime, intervals: Intervals) -> int:
        if intervals.fixed:
            return intervals.fixed
        if stop not in self.stops:
            return intervals.normal  # new stop or no ridership loaded: no evidence either way
        dt = "WEEKDAY" if day_type(now.date()) == "wd" else "WEEKENDS/HOLIDAY"
        taps = self.tap_ins.get((dt, now.hour, stop), 0.0)  # LTA omits stop-hours with no taps
        if taps >= intervals.fast_min_tap_ins:
            return intervals.fast
        if taps < intervals.slow_max_tap_ins:
            return intervals.slow
        return intervals.normal


def dry_run(windows: Windows, ridership: Ridership, intervals: Intervals) -> None:
    now = datetime.now(SG)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    per_minute = []
    for m in range(24 * 60):
        t = midnight + timedelta(minutes=m)
        per_minute.append(sum(60 / ridership.interval(s, t, intervals) for s in active_stops(windows, t)))
    by_interval: dict[int, int] = {}
    for s in active_stops(windows, now):
        iv = ridership.interval(s, now, intervals)
        by_interval[iv] = by_interval.get(iv, 0) + 1
    print(f"Ridership loaded for {len(ridership.stops):,} stops")
    print(f"Stops active now ({now:%a %H:%M}): " + ", ".join(f"{n:,} every {iv}s" for iv, n in sorted(by_interval.items())))
    print(f"Calls today ({day_type(now.date())} timetable): {sum(per_minute):,.0f} (LTA threshold: 10,000,000)")
    print(f"Peak: {max(per_minute) / 60:,.0f} requests/second")


# ---- Polling ----

class Poller:
    """Fetches stops on worker threads and collects the results for the main thread."""

    def __init__(self, client: LTADataMall, keep_raw: bool):
        self.client = client
        self.keep_raw = keep_raw
        self.tracker = ArrivalTracker()
        self.lock = threading.Lock()
        self.in_flight: set[str] = set()
        self._reset()

    def _reset(self) -> None:
        self.events: list[tuple] = []
        self.snapshots: list[tuple] = []
        # Arrivals implied by a stop going from buses listed to an empty response; kept
        # apart until we know whether this flush was an API outage
        self.emptied_events: list[tuple] = []
        self.emptied_stops = 0
        self.had_buses = 0  # polls of stops whose previous poll listed buses
        self.ok = self.failed = 0

    def claim(self, stop: str) -> bool:
        """Mark a stop as being polled; False if its previous poll hasn't finished."""
        with self.lock:
            if stop in self.in_flight:
                return False
            self.in_flight.add(stop)
            return True

    def poll(self, stop: str) -> None:
        try:
            services = self.client.get_bus_arrivals(stop)
        except Exception as e:
            log.debug("stop %s failed: %s", stop, e)
            with self.lock:
                self.failed += 1
                self.in_flight.discard(stop)
            return
        polled_at = datetime.now(timezone.utc)
        rows = flatten_arrivals(stop, services, polled_at)
        with self.lock:
            self.ok += 1
            had_buses = self.tracker.has_buses(stop)
            self.had_buses += had_buses
            emptied = had_buses and not rows
            events = [
                tuple(_local_value(e[c]) for c in EVENT_COLUMNS) for e in self.tracker.update(stop, rows, polled_at)
            ]
            if emptied:
                self.emptied_stops += 1
                self.emptied_events.extend(events)
            else:
                self.events.extend(events)
            if self.keep_raw:
                self.snapshots.extend(tuple(_local_value(r[c]) for c in SNAPSHOT_COLUMNS) for r in rows)
            self.in_flight.discard(stop)

    def drain(self) -> tuple[list[tuple], list[tuple], int, int, int]:
        """Collect results since the last drain. Also returns how many polls are still running."""
        with self.lock:
            events, snapshots, ok, failed = self.events, self.snapshots, self.ok, self.failed
            if self.emptied_stops >= max(OUTAGE_MIN_STOPS, OUTAGE_MIN_SHARE * self.had_buses):
                log.warning(
                    "%d stops returned no data at once; treating as an API outage and discarding %d arrivals",
                    self.emptied_stops, len(self.emptied_events),
                )
            else:
                events = events + self.emptied_events
            in_flight = len(self.in_flight)
            self._reset()
        return events, snapshots, ok, failed, in_flight


# ---- Writing ----

class Writer:
    """Inserts rows into the local store, holding on to them if a write fails (e.g. disk full)."""

    MAX_PENDING = 1_000_000  # per table; past this, drop the oldest rather than run out of memory

    def __init__(self, local: sqlite3.Connection):
        self.local = local
        self.pending: dict[str, list[tuple]] = {}

    def write(self, table: str, columns: list[str], rows: list[tuple]) -> None:
        pending = self.pending.setdefault(table, [])
        pending.extend(rows)
        if not pending:
            return
        try:
            with self.local:
                self.local.executemany(
                    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", pending
                )
            pending.clear()
        except sqlite3.Error as e:
            log.warning("writing %s failed, retrying next flush (%d rows pending): %s", table, len(pending), e)
            if len(pending) > self.MAX_PENDING:
                del pending[: len(pending) - self.MAX_PENDING]


# ---- Main loop ----

def run(local: sqlite3.Connection, fixed_stops: list[str] | None, keep_raw: bool, workers: int, intervals: Intervals) -> None:
    poller = Poller(LTADataMall(pool_size=workers), keep_raw)
    writer = Writer(local)
    stopping = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    stop_codes = ",".join(fixed_stops) if fixed_stops else None

    def flush() -> int:
        events, snapshots, ok, failed, in_flight = poller.drain()
        writer.write("arrival_events", EVENT_COLUMNS, events)
        if keep_raw:
            writer.write("arrival_snapshots", SNAPSHOT_COLUMNS, snapshots)
        # Records that we were looking, so analysis can tell "no bus came" from a gap in polling
        writer.write("poller_cycles", CYCLE_COLUMNS, [(time.time(), ok, failed, stop_codes)])
        log.info("%d polls, %d failed, %d arrivals, %d still running", ok, failed, len(events), in_flight)
        return ok + failed

    windows: Windows = {dt: {} for dt in DAY_TYPES}
    ridership = Ridership([])
    loaded_hour = None
    calls_today, calls_date = 0, datetime.now(SG).date()
    due: dict[str, float] = {}  # stop -> monotonic time of its next poll
    interval_of: dict[str, int] = {}
    planned_minute = None
    next_flush = time.monotonic() + FLUSH_SECONDS
    pool = ThreadPoolExecutor(workers)
    try:
        while not stopping.is_set():
            now = datetime.now(SG)
            if now.date() != calls_date:
                log.info("API calls on %s: %d", calls_date, calls_today)
                calls_today, calls_date = 0, now.date()

            # Re-read the local cache hourly to pick up daily.py's refresh; it's cheap
            hour = now.replace(minute=0, second=0, microsecond=0)
            if hour != loaded_hour:
                windows, ridership = load_windows(local), Ridership.load(local)
                if not fixed_stops and not any(windows.values()):
                    log.warning("no timetable in the local cache; run daily.py first")
                if not ridership.stops and not intervals.fixed:
                    log.warning("no ridership in the local cache; polling every stop every %ds", intervals.normal)
                loaded_hour = hour

            # Which stops and how often only change by the minute
            minute = now.replace(second=0, microsecond=0)
            if minute != planned_minute:
                stops = fixed_stops or active_stops(windows, now)
                interval_of = {s: ridership.interval(s, now, intervals) for s in stops}
                for s in list(due):
                    if s not in interval_of:
                        del due[s]
                for s, iv in interval_of.items():
                    # Newly active stops start at a random point in their interval, so they
                    # don't all fire together
                    due.setdefault(s, time.monotonic() + random.uniform(0, iv))
                planned_minute = minute

            tick = time.monotonic()
            for s, at in due.items():
                if at <= tick and poller.claim(s):
                    pool.submit(poller.poll, s)
                    # Keep the cadence, but don't try to catch up on missed polls
                    due[s] = max(at + interval_of[s], tick)

            if tick >= next_flush:
                calls_today += flush()
                next_flush += FLUSH_SECONDS
            stopping.wait(TICK_SECONDS)
    finally:
        log.info("shutting down")
        pool.shutdown(wait=True, cancel_futures=True)
        flush()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    defaults = Intervals()
    parser.add_argument("--stops", help="comma-separated stop codes to poll all day, ignoring the timetable")
    parser.add_argument("--raw", action="store_true", help="also store every raw API row (small stop lists only)")
    parser.add_argument("--dry-run", action="store_true", help="print today's API call budget and exit")
    parser.add_argument("--workers", type=int, default=64, help="concurrent requests (default 64)")
    parser.add_argument("--interval", type=int, help="poll every stop at this many seconds, ignoring ridership")
    parser.add_argument(
        "--fast-min-tap-ins", type=float, default=defaults.fast_min_tap_ins,
        help=f"tap-ins/hour at or above which a stop is polled every {defaults.fast}s (default {defaults.fast_min_tap_ins:g})",
    )
    parser.add_argument(
        "--slow-max-tap-ins", type=float, default=defaults.slow_max_tap_ins,
        help=f"tap-ins/hour below which a stop is polled every {defaults.slow}s (default {defaults.slow_max_tap_ins:g})",
    )
    args = parser.parse_args()
    intervals = Intervals(
        fast_min_tap_ins=args.fast_min_tap_ins, slow_max_tap_ins=args.slow_max_tap_ins, fixed=args.interval
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    local = local_store.connect()
    if args.dry_run:
        dry_run(load_windows(local), Ridership.load(local), intervals)
        return
    stops = [s.strip() for s in args.stops.split(",") if s.strip()] if args.stops else None
    if not stops and not local.execute("SELECT 1 FROM route_times LIMIT 1").fetchone():
        sys.exit("The local timetable cache is empty: run daily.py first")
    run(local, stops, args.raw, args.workers, intervals)


if __name__ == "__main__":
    main()
