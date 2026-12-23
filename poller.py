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
from tracker import MAX_GAP, ArrivalTracker

SG = ZoneInfo("Asia/Singapore")
BUFFER_MINUTES = 30
FLUSH_SECONDS = 60  # how often results are written and a poller_cycles row is logged
TICK_SECONDS = 0.25  # scheduler resolution
# Public holidays run the Sunday timetable. We don't know them, so a holiday uses its
# weekday's window, which starts no later than Sunday's: it over-polls, it doesn't miss.
DAY_TYPES = ("wd", "sat", "sun")

# During API maintenance every stop returns an empty response, which would otherwise read
# as every listed bus having arrived. The timetable tells most of those apart: a stop that's
# between its first bus and LAST_BUS_MARGIN before its last should list something. If it
# doesn't, it's "dark": the empty response isn't believed and its last known buses are kept,
# so a short outage is bridged by the next good poll.
LAST_BUS_MARGIN = 15  # minutes; the last bus can be early, and then the stop is rightly empty
# It's a blackout when more than this share of the stops that should list buses are dark.
# With enough dark stops a smaller share will do: by the timetable at most 1% are ever
# rightly empty then (only peak-hour services, in between).
DARK_SHARE = 0.5
DARK_SHARE_MANY = 0.2
# Judged on each stop's latest poll in this long, which has to cover the slowest interval:
# with a handful of stops, one flush may only include the one that's rightly empty
DARK_WINDOW = timedelta(seconds=150)
# A stop that's still dark after this long, with no blackout, is believed: its services have
# a gap. As long as the tracker can compare across, so its last bus isn't lost.
BELIEVE_DARK_AFTER = MAX_GAP

# Near and after the last bus the timetable can't help. There, if within one flush at least
# this many stops (and this share of polls of stops that had buses listed) go empty, it's
# also an outage. At the end of the night they empty out a few at a time, well under the
# share. Either way the arrivals those empties implied are discarded.
OUTAGE_MIN_STOPS = 50
OUTAGE_MIN_SHARE = 0.2
# Once the stops are empty nothing is left to go empty, so an outage lasts until polls list
# buses at this fraction of the rate they did before it
OUTAGE_OVER_SHARE = 0.5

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


def load_windows(local: sqlite3.Connection, before: int = BUFFER_MINUTES, after: int = BUFFER_MINUTES) -> Windows:
    """Per stop and day type, when any of its services run: from `before` minutes before the
    first bus to `after` minutes after the last (negative for before it).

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
            start, end = first - before, last + after
            if last < first:
                end += 24 * 60  # last bus is after midnight
            if start <= end:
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

@dataclass
class Cycle:
    """One flush's worth of polling, held back until the next flush can confirm it."""

    ended_at: float
    ok: int
    failed: int
    dark: int  # polls that found a stop dark; failed in a blackout, otherwise fine
    # Arrivals implied by a stop near its last bus going empty: real at the end of the
    # night, false in an outage
    emptied_events: list[tuple]
    stalled: bool  # polls were running but none finished
    blackout: bool = False
    lost: bool = False  # an outage cost us arrivals, so coverage has to break here

    def row(self) -> tuple[float, int, int] | None:
        """(ended_at, stops_ok, stops_failed) for poller_cycles, or None if there's nothing to vouch for."""
        if self.lost:
            return (self.ended_at, 0, max(1, self.ok + self.failed + self.dark))
        if self.stalled:
            return None
        if self.blackout:
            return (self.ended_at, self.ok, self.failed + self.dark)
        return (self.ended_at, self.ok + self.dark, self.failed)


@dataclass
class Drained:
    events: list[tuple]
    snapshots: list[tuple]
    cycles: list[tuple[float, int, int]]
    ok: int
    failed: int
    dark: int
    in_flight: int  # polls still running
    first_error: str | None


class Poller:
    """Fetches stops on worker threads and collects the results for the main thread."""

    def __init__(self, client: LTADataMall, keep_raw: bool):
        self.client = client
        self.keep_raw = keep_raw
        self.tracker = ArrivalTracker()
        self.lock = threading.Lock()
        self.in_flight: set[str] = set()
        self.held: Cycle | None = None  # the previous flush, awaiting this one's verdict
        self.in_outage = False
        self.normal_share = 0.0  # share of polls that listed buses in the last normal flush
        self.should_list: set[str] = set()  # stops with buses due by the timetable; set by run()
        self.expected: dict[str, datetime] = {}  # those we've polled -> last time
        self.dark: dict[str, datetime] = {}  # of those, ones listing none -> since when
        self.believed_empty: set[str] = set()  # dark for so long that it must be true
        self._reset()

    def _reset(self) -> None:
        self.events: list[tuple] = []
        self.snapshots: list[tuple] = []
        self.emptied_events: list[tuple] = []  # see Cycle
        self.emptied_stops = 0
        self.had_buses = 0  # polls of stops whose previous poll listed buses
        self.listed = 0  # polls that listed buses
        self.ok = self.failed = self.dark_polls = 0
        self.first_error: str | None = None

    def claim(self, stop: str) -> bool:
        """Mark a stop as being polled; False if its previous poll hasn't finished."""
        with self.lock:
            if stop in self.in_flight:
                return False
            self.in_flight.add(stop)
            return True

    def poll(self, stop: str) -> None:
        """Poll one stop. Never raises: the thread pool would swallow it, and a stop left
        in `in_flight` would never be polled again."""
        try:
            self._poll(stop)
        except Exception as e:
            log.debug("stop %s failed", stop, exc_info=True)
            with self.lock:
                self.failed += 1
                self.first_error = self.first_error or f"stop {stop}: {type(e).__name__}: {e}"
        finally:
            with self.lock:
                self.in_flight.discard(stop)

    def _poll(self, stop: str) -> None:
        services = self.client.get_bus_arrivals(stop)
        polled_at = datetime.now(timezone.utc)
        # A response we can't fully read fails the whole poll: dropping only the unreadable
        # part would look like those buses had arrived
        rows = flatten_arrivals(stop, services, polled_at)
        with self.lock:
            if rows:
                self.believed_empty.discard(stop)
            if stop in self.should_list and stop not in self.believed_empty:
                self.expected[stop] = polled_at
                if not rows:
                    self.dark.setdefault(stop, polled_at)
                    self.dark_polls += 1
                    return
            else:
                self.expected.pop(stop, None)
            self.dark.pop(stop, None)
            had_buses = self.tracker.has_buses(stop)
            self.had_buses += had_buses
            self.listed += bool(rows)
            emptied = had_buses and not rows
            events = self._arrivals(stop, rows, polled_at)
            if emptied:
                self.emptied_stops += 1
                self.emptied_events.extend(events)
            else:
                self.events.extend(events)
            if self.keep_raw:
                self.snapshots.extend(tuple(_local_value(r[c]) for c in SNAPSHOT_COLUMNS) for r in rows)
            self.ok += 1

    def _arrivals(self, stop: str, rows: list[dict], polled_at: datetime) -> list[tuple]:
        return [tuple(_local_value(e[c]) for c in EVENT_COLUMNS) for e in self.tracker.update(stop, rows, polled_at)]

    def _check_blackout(self) -> bool:
        """Whether too many of the stops that should list buses are dark for it to be true."""
        since = datetime.now(timezone.utc) - DARK_WINDOW
        recent = [stop for stop, polled_at in self.expected.items() if polled_at >= since]
        dark = sum(stop in self.dark for stop in recent)
        share = DARK_SHARE_MANY if dark >= OUTAGE_MIN_STOPS else DARK_SHARE
        if dark <= share * len(recent):
            return False
        log.warning("%d of %d stops that should have buses list none; treating as an API outage", dark, len(recent))
        return True

    def _believe_dark(self) -> list[tuple]:
        """Accept that stops which have been dark for long enough are empty, and return their last arrivals."""
        now, events = datetime.now(timezone.utc), []
        for stop, since in list(self.dark.items()):
            if now - since >= BELIEVE_DARK_AFTER:
                events += self._arrivals(stop, [], since)
                self.believed_empty.add(stop)
                self.expected.pop(stop, None)
                del self.dark[stop]
        return events

    def _check_outage(self) -> bool:
        """Whether so many stops near their last bus went empty at once that it can't be true."""
        if self.in_outage:
            # The flush in which it recovers still counts: its first polls may have been empty
            if self.listed and self.listed >= OUTAGE_OVER_SHARE * self.normal_share * self.ok:
                self.in_outage = False
                log.warning("API outage over: stops are listing buses again")
            return True
        if self.emptied_stops >= max(OUTAGE_MIN_STOPS, OUTAGE_MIN_SHARE * self.had_buses):
            self.in_outage = True
            log.warning(
                "%d of %d polls returned no buses, %d of them just emptied; treating as an API outage",
                self.ok - self.listed, self.ok, self.emptied_stops,
            )
            return True
        if self.ok:
            self.normal_share = self.listed / self.ok
        return False

    def drain(self, final: bool = False) -> Drained:
        """Collect results since the last drain.

        Each flush's cycle, and its arrivals that depend on it not being an outage, come out
        one drain late: an outage that starts just before a flush empties too few stops to
        be recognised until the next one. `final` releases everything, for shutdown.
        """
        with self.lock:
            blackout, outage = self._check_blackout(), self._check_outage()
            stalled = bool(self.in_flight) and not (self.ok or self.failed or self.dark_polls)
            current = Cycle(time.time(), self.ok, self.failed, self.dark_polls, self.emptied_events, stalled)
            pending = [c for c in (self.held, current) if c]
            if blackout or outage:
                for cycle in pending:
                    cycle.blackout = True
                    cycle.lost = cycle.lost or outage or bool(cycle.emptied_events)
                # The outage explains the dark stops, so start their clocks again
                self.dark = dict.fromkeys(self.dark, datetime.now(timezone.utc))
                events = self.events
            else:
                events = self.events + self._believe_dark()
            released = pending if final else pending[:-1]
            self.held = None if final else current

            for cycle in released:
                if not cycle.lost:
                    events = events + cycle.emptied_events
                elif cycle.emptied_events:
                    log.warning("discarded %d arrivals implied by the outage", len(cycle.emptied_events))
            drained = Drained(
                events, self.snapshots, [row for c in released if (row := c.row())],
                self.ok, self.failed, self.dark_polls, len(self.in_flight), self.first_error,
            )
            self._reset()
        return drained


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

    def flush(final: bool = False) -> int:
        d = poller.drain(final)
        writer.write("arrival_events", EVENT_COLUMNS, d.events)
        if keep_raw:
            writer.write("arrival_snapshots", SNAPSHOT_COLUMNS, d.snapshots)
        # Records that we were looking, so analysis can tell "no bus came" from a gap in polling
        writer.write("poller_cycles", CYCLE_COLUMNS, [(*cycle, stop_codes) for cycle in d.cycles])
        polls = d.ok + d.failed + d.dark
        log.info(
            "%d polls, %d failed, %d empty for no reason, %d arrivals, %d still running",
            polls, d.failed, d.dark, len(d.events), d.in_flight,
        )
        if d.first_error:
            log.warning("first failure: %s", d.first_error)
        return polls

    windows: Windows = {dt: {} for dt in DAY_TYPES}
    listing_windows = windows  # when each stop should list buses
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
                listing_windows = load_windows(local, before=0, after=-LAST_BUS_MARGIN)
                if not any(windows.values()):
                    log.warning(
                        "no timetable in the local cache; run daily.py first%s",
                        ". Until then an API outage will look like buses arriving" if fixed_stops else "",
                    )
                if not ridership.stops and not intervals.fixed:
                    log.warning("no ridership in the local cache; polling every stop every %ds", intervals.normal)
                loaded_hour = hour

            # Which stops and how often only change by the minute
            minute = now.replace(second=0, microsecond=0)
            if minute != planned_minute:
                stops = fixed_stops or active_stops(windows, now)
                interval_of = {s: ridership.interval(s, now, intervals) for s in stops}
                poller.should_list = set(active_stops(listing_windows, now))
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
        flush(final=True)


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
