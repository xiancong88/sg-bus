"""Does the history predict waits better than LTA's published frequency alone?

Usage:
    DATABASE_URL=... python backtest.py                       # the last 14 days, up to 50 stops
    DATABASE_URL=... python backtest.py --stops 11361,11369 --days 28

Goes back to each recent day and predicts it from only the history that had been packed by
then, once in every half hour for every service, then compares with when the bus actually
came. The timetable prediction uses LTA's first and last bus and published frequency. Run it
before trusting predict.py on a new set of stops, and after changing how it predicts.
"""
from __future__ import annotations

import argparse
import math
import os
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

import psycopg

from pack_arrivals import FINISHED_AFTER_DAYS
from predict import HORIZON_MIN, LOOKBACK_DAYS, Service, load_services, predict, quantile, timetable_samples

MIN_TEST_DAYS = 5  # fewer than this say nothing about whether a difference is luck
GROUPS = [("up to 10 min", 0, 10), ("10 to 20 min", 10, 20), ("over 20 min", 20, math.inf)]


@dataclass
class Trial:
    """One prediction of one wait. Errors are in minutes, between the median and the actual wait."""

    day: date
    headway: float
    history_error: float
    timetable_error: float
    history_late: bool  # the wait was longer than the "9 in 10" estimate
    timetable_late: bool


def trials(service: Service, days: list[date], every: int = 30) -> list[Trial]:
    """Predict each of `days` once in every `every` minutes that the service runs.

    At a random moment, not on the hour: a bus every 15 minutes is always at the same point
    in its cycle at :00 and :30, so the timetable's "half the gap" would be right or wrong
    every time by luck.

    Arriving right on the first or last bus is left out, up to two buses before the last.
    Just missing the last one is an hour's error against a timetable that says 0 minutes: one
    of those a day outweighs everything else, and makes history look better than it is.
    """
    out = []
    for d in days:
        kind = service.day_type(d)
        spans = service.times.get(kind, [])
        rng = random.Random(f"{service.name} {d}")  # the same moments on every run
        for start in range(0, max((last for _, last in spans), default=0), every):
            minute = start + rng.randrange(every)
            headway = service.headway(minute)
            if headway is None or not any(first < minute <= last - 2 * headway for first, last in spans):
                continue
            actual = service.wait_on(d, minute)
            if actual is None:
                continue
            p = predict(service, d, minute, until=d - timedelta(days=FINISHED_AFTER_DAYS))
            if not p or not p.days:
                continue  # nothing to compare: it's the timetable either way
            timetable = timetable_samples(service, kind, minute)
            out.append(Trial(
                d, headway, error(p.wait, actual), error(quantile(timetable, 0.5), actual),
                actual > p.late, actual > quantile(timetable, 0.9),
            ))
    return out


def error(predicted: float, actual: float) -> float:
    return abs(min(predicted, HORIZON_MIN) - min(actual, HORIZON_MIN))


def mean(values) -> float:
    values = list(values)
    return sum(values) / len(values)


def gain_range(group: list[Trial], rounds: int = 1000) -> tuple[float, float] | None:
    """95% range for how many minutes closer the history is, or None with too few days.

    Whole days are resampled, not single predictions: one bad day affects many at once, so
    treating them as independent would make luck look like proof.
    """
    by_day: dict[date, list[float]] = defaultdict(list)
    for t in group:
        by_day[t.day].append(t.timetable_error - t.history_error)
    if len(by_day) < MIN_TEST_DAYS:
        return None
    totals = [(sum(gains), len(gains)) for gains in by_day.values()]
    rng = random.Random(0)
    means = []
    for _ in range(rounds):
        picked = rng.choices(totals, k=len(totals))
        means.append(sum(total for total, _ in picked) / sum(n for _, n in picked))
    means.sort()
    return means[int(0.025 * rounds)], means[int(0.975 * rounds) - 1]


def verdict(group: list[Trial]) -> str:
    gain = mean(t.timetable_error - t.history_error for t in group)
    span = gain_range(group)
    if span is None:
        return f"too few days to say (needs {MIN_TEST_DAYS})"
    low, high = span
    if low > 0:
        return f"history is better by {gain:.1f} min ({low:.1f} to {high:.1f})"
    if high < 0:
        return f"the timetable is better by {-gain:.1f} min ({-high:.1f} to {-low:.1f})"
    return f"no clear difference ({low:+.1f} to {high:+.1f} min)"


def report(all_trials: list[Trial]) -> list[str]:
    rows = [("Buses every", "Predictions", "Days", "Off by: history", "timetable", "Verdict (95% range)")]
    groups = [(name, [t for t in all_trials if low < t.headway <= high]) for name, low, high in GROUPS]
    for name, group in [*groups, ("all", all_trials)]:
        if group:
            rows.append((
                name, f"{len(group):,}", str(len({t.day for t in group})),
                f"{mean(t.history_error for t in group):.1f} min", f"{mean(t.timetable_error for t in group):.1f} min",
                verdict(group),
            ))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    lines.append("")
    lines.append(
        "Waits longer than the 9-in-10 estimate (should be 10%):"
        f" history {mean(t.history_late for t in all_trials):.0%}, timetable {mean(t.timetable_late for t in all_trials):.0%}"
    )
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stops", help="comma-separated stop codes (default: a random sample of those with history)")
    parser.add_argument("--sample", type=int, default=50, help="how many stops to sample (default 50)")
    parser.add_argument("--days", type=int, default=14, help="how many recent days to predict (default 14)")
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL to your Neon connection string")

    with psycopg.connect(database_url, autocommit=True) as conn:
        (last,) = conn.execute("SELECT max(service_date) FROM packed_days").fetchone()
        if not last:
            sys.exit("No history has been packed yet")
        days = [last - timedelta(days=n) for n in range(args.days)]
        if args.stops:
            stops = [s.strip() for s in args.stops.split(",") if s.strip()]
        else:
            stops = [s for (s,) in conn.execute(
                "SELECT DISTINCT bus_stop_code FROM daily_arrivals WHERE service_date > %s ORDER BY 1", (days[-1],))]
            if len(stops) > args.sample:
                stops = sorted(random.Random(0).sample(stops, args.sample))
        since = days[-1] - timedelta(days=FINISHED_AFTER_DAYS + LOOKBACK_DAYS)
        found = []
        for stop in stops:
            for service in load_services(conn, stop, since):
                # Where it starts we only know the schedule, not when the bus really left, so
                # there's nothing to check a prediction against
                if not service.starts_here:
                    found += trials(service, days)
    if not found:
        sys.exit(
            "Nothing to compare: it needs a predicted day and an earlier one of the same kind,"
            " at stops that aren't the first on a service's route"
        )
    print(f"{len(stops)} stops, {days[-1]:%d %b} to {last:%d %b %Y}\n")
    print("\n".join(report(found)))


if __name__ == "__main__":
    main()
