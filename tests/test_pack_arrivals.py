from datetime import date, datetime, timedelta

import pytest

from pack_arrivals import SG, clip_runs, coverage_runs, pack_events, service_date_of, sg_midnight

DAY = date(2026, 10, 26)


def ts(d: date, hh: int, mm: int, ss: int = 0) -> float:
    return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=SG).timestamp()


def arrival(t: float, stop="S", service="92", visit=1, monitored=1, destination="END") -> tuple:
    return (stop, service, destination, visit, t, t - 20, t + 40, monitored)


@pytest.mark.parametrize(
    "t, cutoff, expected",
    [
        (ts(DAY, 8, 0), 175, DAY),
        (ts(DAY + timedelta(days=1), 0, 20), 175, DAY),  # last bus after midnight
        (ts(DAY + timedelta(days=1), 2, 54), 175, DAY),
        (ts(DAY + timedelta(days=1), 2, 55), 175, DAY + timedelta(days=1)),
    ],
)
def test_service_date_of(t, cutoff, expected):
    assert service_date_of(t, cutoff) == expected


def test_pack_events_assigns_service_day_and_units():
    nxt = DAY + timedelta(days=1)
    rows = [
        arrival(ts(DAY, 5, 30)),
        arrival(ts(nxt, 0, 20)),  # still DAY's service
        arrival(ts(nxt, 5, 30)),  # next day's: excluded
        arrival(ts(DAY, 8, 0), visit=2),
    ]
    packed = {(r[0], r[1], r[2]): r[5] for r in pack_events(rows, DAY, {("S", "92"): 175})}
    assert packed[("S", "92", 1)] == [(5 * 3600 + 1800) // 4, (24 * 3600 + 1200) // 4]
    assert packed[("S", "92", 2)] == [8 * 3600 // 4]
    assert all(r[3] == DAY for r in pack_events(rows, DAY, {}))


def test_pack_events_clamps_estimate_to_poll_window():
    t = ts(DAY, 8, 0)
    # LTA's last prediction was 08:05 but the bus was gone by 08:01: it passed by then
    (row,) = pack_events([("S", "92", "END", 1, t + 300, t, t + 60, 1)], DAY, {})
    assert row[5] == [round((t + 60 - sg_midnight(DAY)) / 4)]


def test_pack_events_keeps_buses_without_gps_apart():
    rows = [arrival(ts(DAY, 8, 0)), arrival(ts(DAY, 9, 0), monitored=0), arrival(ts(DAY, 9, 0), service="7", monitored=0)]
    packed = {r[1]: r[5:] for r in pack_events(rows, DAY, {})}
    assert packed == {"92": ([8 * 900], [9 * 900]), "7": ([], [9 * 900])}


def test_buses_without_gps_keep_their_scheduled_time():
    t = ts(DAY, 8, 0)
    rows = [
        ("S", "92", "END", 1, t, t + 62, t + 83, 0),  # LTA lists it for over a minute after it's due
        ("S", "92", "END", 1, t + 600, t + 560, t + 580, 0),  # missing from one response...
        ("S", "92", "END", 1, t + 600, t + 662, t + 683, 0),  # ...and back in the next
    ]
    ((*_, gps, no_gps),) = pack_events(rows, DAY, {})
    assert (gps, no_gps) == ([], [7200, 7350])


def test_pack_events_keeps_destinations_apart():
    rows = [arrival(ts(DAY, 8, 0)), arrival(ts(DAY, 8, 4), destination="OTHER"), arrival(ts(DAY, 8, 8), destination=None)]
    assert {r[4]: r[5] for r in pack_events(rows, DAY, {})} == {"END": [7200], "OTHER": [7260], "": [7320]}


def test_coverage_runs_split_on_gaps_and_failures():
    base = ts(DAY, 6, 0)
    cycles = [(base + 60 * i, 100, 0, None) for i in range(10)]  # 06:00-06:09
    cycles += [(base + 60 * 20, 100, 0, None)]  # 11-minute gap: new run
    cycles += [(base + 60 * 21, 50, 50, None)]  # half failed: doesn't count
    cycles += [(base, 3, 0, "A,B")]  # a --stops run is tracked separately
    runs = sorted(coverage_runs(cycles), key=lambda r: (r[2] or "", r[0]))
    assert runs == [
        (base, base + 540, None),
        (base + 1200, base + 1200, None),
        (base, base, "A,B"),
    ]


@pytest.mark.parametrize(
    "bad_cycle, runs",
    [
        pytest.param((50, 50), 1, id="failures the tracker compares across"),
        pytest.param((0, 100), 2, id="nothing succeeded, or an outage: arrivals were lost"),
        pytest.param((0, 0), 1, id="nothing to poll"),
    ],
)
def test_one_bad_minute(bad_cycle, runs):
    cycles = [(60 * i, 100, 0, None) for i in range(10)]
    cycles[5] = (300, *bad_cycle, None)
    assert len(coverage_runs(cycles)) == runs


def test_clip_runs():
    assert clip_runs([(0, 5, None), (8, 30, None), (40, 50, None)], 10, 20) == [(10, 20, None)]
