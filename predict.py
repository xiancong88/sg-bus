"""Predict when buses will reach a stop at a future date and time, from the packed history.

Usage:
    DATABASE_URL=... python predict.py 11361 "2026-12-28 08:00"               # every service at the stop
    DATABASE_URL=... python predict.py 11361 "2026-12-28 08:00" --service 92

For each past day of the same kind (weekday, Saturday, or Sunday and public holiday) it looks
up how long you'd have waited for the next bus, and gives the middle of those waits and the
range that covers 8 days in 10. LTA's published frequency counts as a few extra days, so a
service with little history leans on the timetable. backtest.py checks whether the history
beats the timetable alone.
"""
from __future__ import annotations

import argparse
import math
import os
import re
import sys
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import psycopg

from pack_arrivals import DEFAULT_CUTOFF_MIN, SG, service_date_of, sg_midnight
from poller import day_type

HORIZON_MIN = 60  # how far ahead we look for the next bus; past this it's "no bus"
WARMUP_SECONDS = 300  # see poller_coverage in schema.sql
LOOKBACK_DAYS = 56  # 8 weeks: long enough for 8 Saturdays, short enough to follow changes

# How the past waits are combined. Chosen on simulated services (6 to 30 minutes apart,
# punctual and irregular, 3 to 25 days of history), not on real buses: check changes with
# backtest.py. Each day counts once, as its waits from up to WINDOW_MIN minutes either side.
# A wider window (10) did better for frequent, irregular buses but blurred punctual,
# infrequent ones far more, and was worse overall.
WINDOW_MIN = 2
TIMETABLE_DAYS = 2  # how many days of history the published frequency counts as

Samples = list[tuple[float, float]]  # (wait in minutes, weight); math.inf = no bus in HORIZON_MIN


@dataclass
class Service:
    """Everything known about one service at one stop. Minutes are since midnight of the
    service day, so 00:20 at the end of the evening is 1460."""

    service_no: str
    times: dict[str, list[tuple[int, int]]]  # day type -> (first bus, last bus), one per route through the stop
    cutoff_min: int = DEFAULT_CUTOFF_MIN  # when its service day ends
    frequencies: list[tuple] = field(default_factory=list)  # LTA's four frequency bands, one row per direction
    tracked: list[float] = field(default_factory=list)  # arrival times, sorted
    untracked: list[float] = field(default_factory=list)  # buses without live GPS, sorted
    coverage: list[tuple[float, float]] = field(default_factory=list)
    holidays: set[date] = field(default_factory=set)
    _waits: dict = field(default_factory=dict, repr=False)

    def day_type(self, d: date) -> str:
        return "sun" if d in self.holidays else day_type(d)

    def service_time(self, at: datetime) -> tuple[date, float]:
        """The service day `at` belongs to, and the minutes since its midnight."""
        d = service_date_of(at.timestamp(), self.cutoff_min)
        return d, (at.timestamp() - sg_midnight(d)) / 60

    def runs(self, kind: str, minute: float) -> bool:
        """Whether the timetable has a bus between `minute` and HORIZON_MIN later."""
        return any(minute <= last and minute + HORIZON_MIN >= first for first, last in self.times.get(kind, []))

    def headway(self, minute: float) -> float | None:
        """LTA's published minutes between buses, or None. With two directions, the more frequent."""
        band = frequency_band(minute)
        published = [h for f in self.frequencies if (h := parse_frequency(f[band]))]
        return min(published, default=None)

    def wait_on(self, d: date, minute: float) -> float | None:
        """How long you'd have waited on service day `d`. math.inf if no bus came, None if we can't tell."""
        key = (d, minute)
        if key not in self._waits:
            self._waits[key] = self._wait_on(d, minute)
        return self._waits[key]

    def _wait_on(self, d: date, minute: float) -> float | None:
        start = sg_midnight(d) + minute * 60
        end = start + HORIZON_MIN * 60
        if not any(a <= start - WARMUP_SECONDS and b >= end for a, b in self.coverage):
            return None

        def first_wait(arrivals: list[float]) -> float:
            i = bisect_left(arrivals, start)
            return (arrivals[i] - start) / 60 if i < len(arrivals) and arrivals[i] < end else math.inf

        wait = first_wait(self.tracked)
        # A bus without GPS was due before it: no telling how long the wait really was
        return None if first_wait(self.untracked) < wait else wait


@dataclass
class Prediction:
    service_no: str
    kind: str  # day type: 'wd', 'sat' or 'sun'
    days: int  # days of history it's based on
    headway: float | None  # LTA's published minutes between buses
    # Waits in minutes: 1 day in 10 is shorter than `early`, half are shorter than `wait`, and
    # 1 in 10 is longer than `late`. math.inf = no bus in HORIZON_MIN.
    early: float
    wait: float
    late: float
    no_bus_share: float  # share of those days when no bus came in HORIZON_MIN


# ---- What LTA publishes ----

def frequency_band(minute: float) -> int:
    """Which of LTA's bands applies: AM peak, AM off-peak, PM peak, PM off-peak. LTA gives none
    before 06:30, so that uses AM off-peak."""
    if 6 * 60 + 30 <= minute < 8 * 60 + 31:
        return 0
    if minute < 17 * 60:
        return 1
    return 2 if minute <= 19 * 60 else 3


def parse_frequency(value: str | None) -> float | None:
    """'08-12' -> 10.0, '15' -> 15.0; '-', '00-00' or anything else -> None."""
    match = re.fullmatch(r"(\d+)(?:-(\d+))?", (value or "").strip())
    if not match:
        return None
    low, high = int(match[1]), int(match[2] or match[1])
    return (low + high) / 2 or None


def timetable_samples(service: Service, kind: str, minute: float) -> Samples:
    """Waits going by the timetable alone, with a total weight of 1. Empty if it doesn't say.

    Between the first and last bus you arrive at a random point between two buses, which
    needs a published frequency. Before the first bus you wait for it, and after that the
    last bus is the latest it can be.
    """
    headway = service.headway(minute)
    if headway is None and any(first < minute <= last for first, last in service.times.get(kind, [])):
        return []
    steps = 20
    samples = []
    for i in range(steps):
        waits = []
        for first, last in service.times.get(kind, []):
            if minute <= first:
                waits.append(first - minute)
            elif minute <= last:
                waits.append(min(headway * (i + 0.5) / steps, last - minute))
        wait = min(waits, default=math.inf)
        samples.append((wait if wait < HORIZON_MIN else math.inf, 1 / steps))
    return samples


# ---- Predicting ----

def history_samples(service: Service, kind: str, minute: float, until: date) -> tuple[int, Samples]:
    """Waits on past days of the same kind up to `until`, each day with a total weight of 1."""
    # Near the last bus, don't mix in people who arrive after it
    room = min((last - minute for first, last in service.times.get(kind, []) if first <= minute <= last), default=math.inf)
    window = int(min(WINDOW_MIN, room))
    days, samples = 0, []
    for ago in range(LOOKBACK_DAYS):
        d = until - timedelta(days=ago)
        if service.day_type(d) != kind:
            continue
        waits = [w for o in range(-window, window + 1) if (w := service.wait_on(d, minute + o)) is not None]
        if waits:
            days += 1
            samples += [(w, 1 / len(waits)) for w in waits]
    return days, samples


def quantile(samples: Samples, q: float) -> float:
    ordered = sorted(samples)
    target = q * sum(weight for _, weight in ordered) - 1e-9
    total = 0.0
    for wait, weight in ordered:
        total += weight
        if total >= target:
            return wait
    return ordered[-1][0]


def predict(service: Service, d: date, minute: float, until: date) -> Prediction | None:
    """The wait for `service` if you reach the stop at `minute` of service day `d` (see
    Service.service_time), from history up to `until`.

    None if it isn't scheduled then, or there's neither history nor a published frequency.
    """
    kind = service.day_type(d)
    if not service.runs(kind, minute):
        return None
    days, history = history_samples(service, kind, minute, until)
    samples = history + [(wait, weight * TIMETABLE_DAYS) for wait, weight in timetable_samples(service, kind, minute)]
    if not samples:
        return None
    return Prediction(
        service.service_no, kind, days, service.headway(minute),
        *(quantile(samples, q) for q in (0.1, 0.5, 0.9)),
        no_bus_share=sum(weight for wait, weight in history if wait == math.inf) / days if days else 0.0,
    )


# ---- Loading ----

def load_services(conn: psycopg.Connection, stop: str, since: date, service_no: str | None = None) -> list[Service]:
    """Every service at `stop` (or just `service_no`), with its history from `since` on."""
    services: dict[str, Service] = {}
    for svc, cutoff in conn.execute(
        "SELECT service_no, cutoff_min FROM service_day_cutoffs"
        " WHERE bus_stop_code = %(stop)s AND service_no = coalesce(%(svc)s::text, service_no)",
        {"stop": stop, "svc": service_no},
    ):
        services[svc] = Service(svc, defaultdict(list), cutoff)
    if not services:
        return []
    params = {"stop": stop, "services": list(services), "since": datetime.combine(since, datetime.min.time(), SG)}

    for svc, kind, first, last in conn.execute(
        "SELECT service_no, day_type, first_min, last_min FROM service_times"
        " WHERE bus_stop_code = %(stop)s AND service_no = ANY (%(services)s)", params,
    ):
        services[svc].times[kind].append((first, last))
    for svc, _, *bands in conn.execute(
        "SELECT DISTINCT service_no, direction, am_peak_freq, am_offpeak_freq, pm_peak_freq, pm_offpeak_freq"
        " FROM bus_routes JOIN bus_services USING (service_no, direction)"
        " WHERE bus_stop_code = %(stop)s AND service_no = ANY (%(services)s)", params,
    ):
        services[svc].frequencies.append(tuple(bands))
    for svc, arrived_at, monitored in conn.execute(
        "SELECT s.service_no, extract(epoch FROM h.arrived_at)::float, h.monitored"
        " FROM unnest(%(services)s::text[]) s(service_no),"
        " stop_history(%(stop)s, s.service_no, %(since)s, now()) h ORDER BY 2", params,
    ):
        (services[svc].tracked if monitored else services[svc].untracked).append(arrived_at)

    # Only from `since`, like the arrivals: before it we'd seem to have watched and seen no bus
    coverage = conn.execute(
        "SELECT extract(epoch FROM greatest(covered_from, %(since)s))::float, extract(epoch FROM covered_to)::float"
        " FROM poller_coverage"
        " WHERE covered_to >= %(since)s AND (stop_codes IS NULL OR %(stop)s = ANY (stop_codes))", params,
    ).fetchall()
    holidays = {h for (h,) in conn.execute("SELECT holiday FROM public_holidays")}
    for service in services.values():
        service.coverage, service.holidays = coverage, holidays
    return list(services.values())


# ---- Command line ----

KIND_NAMES = {"wd": ("weekday", "weekdays"), "sat": ("Saturday", "Saturdays"), "sun": ("Sunday/holiday", "Sundays/holidays")}


def clock(at: datetime, wait: float) -> str:
    if wait == math.inf:
        return f"after {at + timedelta(minutes=HORIZON_MIN):%H:%M}"
    return f"{at + timedelta(minutes=round(wait)):%H:%M}"


def basis(p: Prediction) -> str:
    published = f"LTA's every {p.headway:g} min" if p.headway else "LTA's first bus time"
    if not p.days:
        return f"no history, only {published}"
    days = f"{p.days} {KIND_NAMES[p.kind][p.days != 1]}"
    return f"only {days}, and {published}" if p.days < 5 and p.headway else days


def describe(services: list[Service], at: datetime, until: date) -> list[str]:
    found = (predict(s, *s.service_time(at), until) for s in services)
    predictions = sorted((p for p in found if p), key=lambda p: (p.wait, p.service_no))
    lines = []
    if predictions:
        rows = [("Service", "Next bus", "Wait", "8 days in 10", "Based on")]
        for p in predictions:
            wait = f"over {HORIZON_MIN} min" if p.wait == math.inf else f"{round(p.wait)} min"
            rows.append((p.service_no, clock(at, p.wait), wait, f"{clock(at, p.early)} to {clock(at, p.late)}", basis(p)))
        widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
        lines += ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    for p in predictions:
        if p.no_bus_share >= 0.05:
            lines.append(f"{p.service_no}: no bus within {HORIZON_MIN} minutes on {p.no_bus_share:.0%} of those days")
    for s in services:
        if len(s.frequencies) > 1:
            lines.append(f"{s.service_no}: stops here in both directions; this is whichever comes first")
    predicted = {p.service_no for p in predictions}
    if missing := sorted(s.service_no for s in services if s.service_no not in predicted):
        lines.append(f"Not running then, or nothing known: {', '.join(missing)}")
    return lines


def parse_time(value: str) -> datetime:
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} isn't a date and time like '2026-12-28 08:00'") from None
    return at.replace(tzinfo=SG) if at.tzinfo is None else at.astimezone(SG)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stop", help="bus stop code, e.g. 11361")
    parser.add_argument("at", type=parse_time, help="when you'll be at the stop, Singapore time, e.g. '2026-12-28 08:00'")
    parser.add_argument("--service", help="just this service (default: every service at the stop)")
    args = parser.parse_args()
    now = datetime.now(SG)
    if args.at < now:
        sys.exit(f"{args.at:%Y-%m-%d %H:%M} is in the past")
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL to your Neon connection string")

    until = now.date() - timedelta(days=1)
    with psycopg.connect(database_url, autocommit=True) as conn:
        stop = conn.execute(
            "SELECT description, road_name FROM bus_stops WHERE bus_stop_code = %s", (args.stop,)
        ).fetchone()
        if not stop:
            sys.exit(f"LTA has no bus stop {args.stop}")
        services = load_services(conn, args.stop, until - timedelta(days=LOOKBACK_DAYS), args.service)
        if not services:
            sys.exit(f"Service {args.service} doesn't stop at {args.stop}" if args.service else f"No services at {args.stop}")
        holidays = dict(conn.execute("SELECT holiday, name FROM public_holidays").fetchall())

    print(f"{args.stop} {', '.join(filter(None, stop))}")
    print(f"{args.at:%a %d %b %Y, %H:%M}")
    for d in sorted({s.service_time(args.at)[0] for s in services} & set(holidays)):
        print(f"{holidays[d]}: Sunday and public holiday timetable")
    print()
    print("\n".join(describe(services, args.at, until)))
    if args.at.year not in {h.year for h in holidays}:
        print(f"No public holidays are loaded for {args.at.year}: on one, this would be wrong")
    if args.at - now < timedelta(minutes=30):
        print("This soon, LTA's live arrival times are better")


if __name__ == "__main__":
    main()
