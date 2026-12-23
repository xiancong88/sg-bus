import random
from datetime import date, timedelta

import pytest

from backtest import Trial, gain_range, report, trials, verdict
from pack_arrivals import sg_midnight
from predict import Service

LAST = date(2026, 10, 23)
DAYS = [LAST - timedelta(days=n) for n in range(14)]


def make_service(bus_times, freq="15-15") -> Service:
    """`bus_times(d)` gives a day's arrivals in minutes, for ten weeks up to LAST."""
    dates = [LAST - timedelta(days=n) for n in range(70)]
    tracked = sorted(sg_midnight(d) + m * 60 for d in dates for m in bus_times(d))
    return Service(
        "92", {k: [(330, 1410)] for k in ("wd", "sat", "sun")}, 150, [(freq,) * 4], tracked, coverage=[(0.0, 4e9)]
    )


@pytest.mark.parametrize("first", [330, 334, 337, 341])  # wherever the buses fall against the clock
def test_history_wins_when_buses_are_punctual(first):
    rng = random.Random(1)
    found = trials(make_service(lambda d: [m + rng.gauss(0, 1) for m in range(first, 1411, 15)]), DAYS)
    assert len({t.day for t in found}) == 14
    assert verdict(found).startswith("history is better")


@pytest.mark.parametrize("seed", range(5))
def test_history_gets_no_credit_when_there_is_nothing_to_learn(seed):
    # Exactly every 15 minutes, but starting at a random moment each day: the published
    # frequency already says all there is to know
    rng = random.Random(seed)

    def bus_times(d):
        start = rng.uniform(330, 345)
        return [start + 15 * n for n in range(72)]

    found = trials(make_service(bus_times), DAYS)
    gain = sum(t.timetable_error - t.history_error for t in found) / len(found)
    assert gain < 0.2
    assert not verdict(found).startswith("history is better")


def test_only_uses_what_was_packed_by_then():
    # The bus moves by 7 minutes on the last two days. Those aren't packed when the last day
    # is predicted, so it must get them wrong
    moved = {LAST, LAST - timedelta(days=1)}
    s = make_service(lambda d: [m + 7 * (d in moved) for m in range(337, 1411, 15)])
    moved_day, normal_day = ([t.history_error for t in trials(s, [d])] for d in (LAST, LAST - timedelta(days=2)))
    assert sum(moved_day) / len(moved_day) > 5
    assert sum(normal_day) / len(normal_day) < 2


def trial(day: int, gain: float) -> Trial:
    return Trial(LAST - timedelta(days=day), 10, 2, 2 + gain, False, False)


def test_one_good_day_is_not_proof():
    # 100 predictions on one day look convincing, but it's one day
    one_day = [trial(0, 5)] * 100 + [trial(n, -0.1) for n in range(1, 8)]
    assert verdict(one_day).startswith("no clear difference")
    assert gain_range([trial(n, 1) for n in range(4)]) is None
    assert verdict([trial(n, 1) for n in range(4)]).startswith("too few days")
    assert verdict([trial(n, -1) for n in range(8)]).startswith("the timetable is better by 1.0")


def test_report_groups_by_frequency():
    lines = report([trial(n, 1) for n in range(8)])
    assert [line.split("  ")[0] for line in lines[1:3]] == ["up to 10 min", "all"]
    assert "should be 10%" in lines[-1]


@pytest.mark.parametrize("freq", ["-", ""])
def test_services_without_a_frequency_are_left_out(freq):
    assert trials(make_service(lambda d: [480], freq=freq), DAYS) == []
