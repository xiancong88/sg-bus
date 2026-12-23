import math
from datetime import date, datetime, timedelta

import pytest

from pack_arrivals import SG, sg_midnight
from predict import (
    Service, describe, frequency_band, history_samples, parse_frequency, parse_time, predict, quantile, timetable_samples,
)

MON = date(2026, 10, 26)
UNTIL = MON - timedelta(days=1)


def hm(hours: int, minutes: float = 0) -> float:
    return hours * 60 + minutes


def service(arrivals=(), untracked=(), days=56, times=((330, 1410),), freq=None, coverage=None, **kwargs) -> Service:
    """A service whose buses come at the same `arrivals` (minutes) on each of the `days` before MON."""
    dates = [MON - timedelta(days=n) for n in range(days, 0, -1)]
    if coverage is None:
        coverage = [(sg_midnight(dates[0]), 4e9)]

    def stamps(minutes):
        return sorted(sg_midnight(d) + m * 60 for d in dates for m in minutes)

    return Service(
        "92", {k: list(times) for k in ("wd", "sat", "sun")}, cutoff_min=150, frequency=freq,
        tracked=stamps(arrivals), untracked=stamps(untracked), coverage=coverage, **kwargs,
    )


EVERY_10 = ("10-10",) * 4


# ---- What LTA publishes ----

@pytest.mark.parametrize(
    "value, expected",
    [("08-12", 10), ("5-08", 6.5), ("15", 15), ("-", None), ("", None), (None, None), ("00-00", None), ("x", None)],
)
def test_parse_frequency(value, expected):
    assert parse_frequency(value) == expected


@pytest.mark.parametrize(
    "minute, band",
    [
        (hm(5, 30), 1), (hm(6, 29), 1), (hm(6, 30), 0), (hm(8, 30), 0), (hm(8, 31), 1), (hm(16, 59), 1),
        (hm(17), 2), (hm(19), 2), (hm(19, 1), 3), (hm(24, 20), 3),
    ],
)
def test_frequency_band(minute, band):
    assert frequency_band(minute) == band


def test_timetable_between_buses_before_the_first_and_near_the_last():
    s = service(freq=EVERY_10)
    waits = [w for w, _ in timetable_samples(s, "wd", hm(12))]
    assert (min(waits), max(waits)) == (0.25, 9.75)
    assert {w for w, _ in timetable_samples(s, "wd", hm(5, 10))} == {20}
    assert max(w for w, _ in timetable_samples(s, "wd", hm(23, 27))) == 3
    assert sum(weight for _, weight in timetable_samples(s, "wd", hm(12))) == pytest.approx(1)


def test_first_bus_needs_no_published_frequency():
    s = service()
    assert {w for w, _ in timetable_samples(s, "wd", hm(5, 10))} == {20}
    assert timetable_samples(s, "wd", hm(12)) == []


# ---- Predicting ----

def test_quantile_uses_weights():
    samples = [(1, 1), (2, 1), (30, 2)]
    assert [quantile(samples, q) for q in (0.1, 0.5, 0.51, 0.9)] == [1, 2, 30, 30]


def test_punctual_bus_is_predicted_to_the_minute():
    p = predict(service([hm(8, 12), hm(8, 42)], freq=("30-30",) * 4), MON, hm(8), UNTIL)
    assert p.days == 40  # weekdays in 8 weeks
    assert p.wait == pytest.approx(12, abs=1)
    assert 10 <= p.early and p.late <= 15
    assert p.no_bus_share == 0


def test_without_history_it_is_the_timetable():
    p = predict(service(freq=EVERY_10, coverage=[]), MON, hm(8), UNTIL)
    assert (p.days, p.headway, p.no_bus_share) == (0, 10, 0)
    assert p.wait == pytest.approx(5, abs=0.5) and p.late == pytest.approx(9, abs=0.5)


def test_history_takes_over_from_the_timetable_as_it_grows():
    # LTA says every 10 minutes, but this one always comes 14 minutes after the hour
    waits = []
    for days in (0, 3, 14, 56):
        s = service([hm(8, 14)], freq=EVERY_10, coverage=[(sg_midnight(MON - timedelta(days=days)), 4e9)])
        waits.append(predict(s, MON, hm(8), UNTIL).wait)
    assert waits == sorted(waits)
    assert waits[0] < 6 and waits[-1] == pytest.approx(14, abs=1)


def test_only_days_of_the_same_kind_count():
    s = service([hm(8, 5)])
    saturday, sunday = MON - timedelta(days=2), MON - timedelta(days=1)
    s.tracked = sorted(t + 600 if datetime.fromtimestamp(t, SG).date().isoweekday() == 6 else t for t in s.tracked)
    assert predict(s, saturday + timedelta(days=7), hm(8), UNTIL).wait == pytest.approx(15, abs=1)
    assert predict(s, sunday + timedelta(days=7), hm(8), UNTIL).wait == pytest.approx(5, abs=1)


def test_future_public_holiday_uses_sundays():
    christmas = date(2026, 12, 25)  # a Friday
    s = service([hm(8, 5)], holidays={christmas})
    assert (predict(s, christmas, hm(8), UNTIL).kind, predict(s, christmas, hm(8), UNTIL).days) == ("sun", 8)
    assert predict(s, christmas - timedelta(days=7), hm(8), UNTIL).kind == "wd"


def test_nothing_after_until_is_used():
    s = service([hm(8, 5)])
    days, _ = history_samples(s, "wd", hm(8), UNTIL - timedelta(days=50))
    assert days == 5  # Monday to Friday of the first week


def test_days_without_a_bus_show_as_long_waits():
    s = service([hm(8, 5)])
    gone = {MON - timedelta(days=n) for n in range(1, 29)}
    s.tracked = [t for t in s.tracked if datetime.fromtimestamp(t, SG).date() not in gone]
    p = predict(s, MON, hm(8), UNTIL)
    assert p.no_bus_share == 0.5
    assert p.late == math.inf


def test_near_the_last_bus_later_arrivals_are_not_mixed_in():
    # The last bus is at 23:30 sharp. At 23:29 you catch it; two minutes later you wouldn't.
    s = service([hm(23, 30)])
    assert predict(s, MON, hm(23, 29), UNTIL).no_bus_share == 0


@pytest.mark.parametrize("minute", [hm(3), hm(23, 31)])
def test_not_running(minute):
    assert predict(service([hm(8)], freq=EVERY_10), MON, minute, UNTIL) is None


def test_nothing_known():
    assert predict(service(coverage=[]), MON, hm(8), UNTIL) is None


def test_after_midnight_belongs_to_the_evening_before():
    s = service(times=[(330, 1460)])
    s.cutoff_min = 175
    assert s.service_time(datetime(2026, 10, 25, 0, 10, tzinfo=SG)) == (date(2026, 10, 24), 1450)
    assert s.service_time(datetime(2026, 10, 25, 8, 0, tzinfo=SG)) == (date(2026, 10, 25), 480)


# ---- Output ----

def test_describe():
    at = datetime(2026, 10, 26, 8, 0, tzinfo=SG)
    history = service([hm(8, 12)])
    no_history = service(freq=EVERY_10, coverage=[])
    no_history.name = "7"
    morning_only = service(times=[(330, 400)])
    morning_only.name = "102B"
    lines = describe([history, no_history, morning_only], at, UNTIL)
    assert lines[1].split() == "7 08:05 5 min 08:01 to 08:09 no history, only LTA's every 10 min".split()
    assert lines[2].split() == "92 08:12 12 min 08:10 to 08:14 40 weekdays".split()
    assert lines[3:] == ["Not running then, or nothing known: 102B"]


def test_describe_says_when_it_only_has_the_schedule():
    lines = describe([service([hm(8, 12)], starts_here=True)], datetime(2026, 10, 26, 8, 0, tzinfo=SG), UNTIL)
    assert lines[1].endswith("40 weekdays of scheduled times")


def test_parse_time_is_singapore_time():
    assert parse_time("2026-12-28 08:00") == datetime(2026, 12, 28, 8, tzinfo=SG)
    assert parse_time("2026-12-28T00:00+00:00").hour == 8
