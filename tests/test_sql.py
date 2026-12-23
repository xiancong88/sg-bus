"""The history as you'd query it: local store -> pack -> SQL functions, on a real Postgres.

The buses are made up so the right answer is known: service 92 comes every 10 minutes at
:04, :14, ..., so whoever arrives on the hour always waits exactly 4 minutes.
"""
from datetime import date, datetime, timedelta

import pytest

import local_store
import pack_arrivals
from pack_arrivals import SG, sg_midnight

MINUTE = 60
MON = date(2026, 10, 26)
SAT, SUN, TUE = MON - timedelta(days=2), MON - timedelta(days=1), MON + timedelta(days=1)


def hm(hours: int, minutes: int = 0) -> int:
    return hours * 60 + minutes


class World:
    """A poller's local store, filled with perfect data up to `today` 04:30 unless told otherwise."""

    def __init__(self, neon, tmp_path, today: date, days: int = 32):
        self.neon, self.today = neon, today
        self.local = local_store.connect(tmp_path / "poller.sqlite3")
        self.end = sg_midnight(today) + hm(4, 30) * MINUTE
        self.dates = [today - timedelta(days=n) for n in range(days, -1, -1)]
        self.stop_codes = None  # as for poller.py --stops
        self.cycles = {}  # ended_at -> (ok, failed)
        for d in self.dates:
            for m in range(24 * 60):
                self.cycles[sg_midnight(d) + m * MINUTE] = (5000, 0)
        neon.execute(
            "INSERT INTO bus_routes (service_no, direction, stop_sequence, bus_stop_code, wd_first_bus, wd_last_bus,"
            " sat_first_bus, sat_last_bus, sun_first_bus, sun_last_bus) VALUES"
            " ('92', 1, 1, 'S', '05:30', '23:30', '05:30', '23:30', '05:30', '23:30'),"
            " ('N', 1, 1, 'S', '22:00', '02:00', '22:00', '02:00', NULL, NULL)"  # no Sunday-night service
        )

    def bus(self, d: date, minute: int, service="92", gps=True):
        t = sg_midnight(d) + minute * MINUTE
        if t < self.end:
            self.local.execute(
                "INSERT INTO arrival_events VALUES ('S', ?, 'X', 1, ?, ?, ?, ?)", (service, t, t - 20, t + 20, gps)
            )

    def service_92(self, skip=lambda d, minute: False, gps=lambda d: True):
        for d in self.dates:
            for minute in range(hm(5, 34), hm(23, 31), 10):
                if not skip(d, minute):
                    self.bus(d, minute, gps=gps(d))

    def lose(self, d: date, start: int, end: int, cycle=None):
        """Drop the cycles in [start, end) minutes, or replace them with (ok, failed)."""
        for m in range(start, end):
            t = sg_midnight(d) + m * MINUTE
            if cycle:
                self.cycles[t] = cycle
            else:
                del self.cycles[t]

    def pack(self):
        self.local.executemany(
            "INSERT INTO poller_cycles VALUES (?, ?, ?, ?)",
            [(t, *c, self.stop_codes) for t, c in self.cycles.items() if t < self.end],
        )
        self.local.commit()
        pack_arrivals.pack(self.neon, self.local, self.today)

    def wait(self, service="92", at="08:00", day_type="wd", **kwargs) -> dict:
        as_of = datetime(self.today.year, self.today.month, self.today.day, 9, 30, tzinfo=SG)
        extra = "".join(f", {k} => %({k})s" for k in kwargs)
        cur = self.neon.execute(
            f"SELECT * FROM typical_wait('S', %(service)s, %(at)s, %(day_type)s, p_as_of => %(as_of)s{extra})",
            {"service": service, "at": at, "day_type": day_type, "as_of": as_of, **kwargs},
        )
        row = dict(zip([c.name for c in cur.description], cur.fetchone()))
        return {k: v if v is None else float(v) for k, v in row.items()}


# ---- typical_wait ----

@pytest.mark.parametrize(
    "today, day_type, days",
    [
        # Asked the day after, when that morning's arrivals aren't packed yet. It mustn't
        # count as a day when no bus came.
        pytest.param(SUN, "sat", 3, id="Sunday about Saturday"),
        pytest.param(MON, "sun", 3, id="Monday about Sunday"),
        pytest.param(TUE, "wd", 19, id="Tuesday about weekdays"),
        pytest.param(SAT, "sun", 4, id="Saturday about Sunday"),
    ],
)
def test_unpacked_days_are_not_days_without_buses(neon, tmp_path, today, day_type, days):
    world = World(neon, tmp_path, today)
    world.service_92()
    world.pack()
    assert world.wait(day_type=day_type) == {
        "days": days, "days_no_bus": 0, "median_wait_min": 4, "p90_wait_min": 4, "days_no_gps": 0,
    }


def test_a_day_when_no_bus_came_counts_as_a_long_wait(neon, tmp_path):
    world = World(neon, tmp_path, TUE)
    bad_day = MON - timedelta(days=7)
    world.service_92(skip=lambda d, minute: d == bad_day and minute < hm(12))
    world.pack()
    wait = world.wait(p_days=10)  # 6 weekdays, the last of them not packed yet
    assert (wait["days"], wait["days_no_bus"], wait["median_wait_min"]) == (5, 1, 4)
    assert wait["p90_wait_min"] > 4


def test_buses_without_gps_are_unknown_not_missing(neon, tmp_path):
    no_gps = {MON - timedelta(days=n) for n in (5, 6, 7, 12, 13)}  # all weekdays
    world = World(neon, tmp_path, TUE)
    world.service_92(gps=lambda d: d not in no_gps)
    world.pack()
    assert world.wait() == {"days": 14, "days_no_bus": 0, "median_wait_min": 4, "p90_wait_min": 4, "days_no_gps": 5}


def test_bus_without_gps_after_the_first_tracked_one_does_not_matter(neon, tmp_path):
    world = World(neon, tmp_path, TUE)
    world.service_92()
    for d in world.dates:
        world.bus(d, hm(8, 9), gps=False)
    world.pack()
    assert world.wait()["days_no_gps"] == 0


@pytest.mark.parametrize(
    "start, end, cycle",
    [
        pytest.param(hm(8, 0), hm(8, 30), (0, 5000), id="API outage"),
        pytest.param(hm(8, 0), hm(8, 3), (0, 5000), id="API outage shorter than the tracker's gap"),
        pytest.param(hm(8, 0), hm(8, 9), None, id="poller down 9 minutes"),
        pytest.param(hm(8, 0), hm(8, 30), (2500, 2500), id="half the requests failing"),
        pytest.param(hm(7, 40), hm(7, 57), None, id="poller only just back"),
    ],
)
def test_days_we_were_not_watching_are_left_out(neon, tmp_path, start, end, cycle):
    world = World(neon, tmp_path, TUE)
    lost_day = MON - timedelta(days=7)
    world.service_92(skip=lambda d, minute: d == lost_day and start - 5 <= minute < hm(12))
    world.lose(lost_day, start, end, cycle)
    world.pack()
    wait = world.wait()
    assert (wait["days"], wait["days_no_bus"], wait["p90_wait_min"]) == (18, 0, 4)
    assert world.wait(at="14:00")["days"] == 19  # the afternoon was fine


@pytest.mark.parametrize(
    "query",
    [
        pytest.param({"service": "NOPE"}, id="service doesn't stop here"),
        pytest.param({"at": "03:30"}, id="closed"),
        pytest.param({"at": "23:45"}, id="after the last bus"),
        pytest.param({"service": "N", "at": "23:00", "day_type": "sun"}, id="doesn't run that day"),
    ],
)
def test_no_answer_when_the_service_does_not_run(neon, tmp_path, query):
    world = World(neon, tmp_path, TUE)
    world.service_92()
    world.pack()
    assert world.wait(**query) == {
        "days": 0, "days_no_bus": 0, "median_wait_min": None, "p90_wait_min": None, "days_no_gps": 0,
    }


def test_after_midnight_is_the_evening_before(neon, tmp_path):
    # N runs Monday to Saturday nights. 00:30 on Monday is Sunday night: no service then.
    world = World(neon, tmp_path, TUE)
    for d in world.dates:
        if d.isoweekday() != 7:
            for minute in range(hm(22, 5), hm(26), 15):
                # On Saturday nights it's 5 minutes later
                world.bus(d, minute + 5 * (d.isoweekday() == 6), service="N")
    world.pack()
    weekday, saturday = (world.wait("N", "00:30", dt) for dt in ("wd", "sat"))
    assert (weekday["days"], weekday["days_no_bus"], weekday["p90_wait_min"]) == (19, 0, 5)
    assert (saturday["days"], saturday["days_no_bus"], saturday["p90_wait_min"]) == (4, 0, 10)


def test_public_holidays_count_as_sundays(neon, tmp_path):
    neon.execute("INSERT INTO public_holidays VALUES (%s, 'Test')", (MON - timedelta(days=7),))
    world = World(neon, tmp_path, TUE)
    world.service_92()
    world.pack()
    assert (world.wait()["days"], world.wait(day_type="sun")["days"]) == (18, 5)


# ---- Packing ----

def test_daily_packing_joins_coverage_into_one_period(neon, tmp_path):
    world = World(neon, tmp_path, MON, days=5)
    world.service_92()
    world.pack()
    ((start, end),) = neon.execute("SELECT covered_from, covered_to FROM poller_coverage").fetchall()
    assert start.timestamp() == sg_midnight(world.dates[0])
    # Up to where the arrivals are complete: the end of the last packed day
    assert end.timestamp() == sg_midnight(MON - timedelta(days=1))


def test_stop_history_flags_buses_without_gps(neon, tmp_path):
    world = World(neon, tmp_path, MON, days=5)
    d = world.dates[1]
    world.bus(d, hm(8, 4))
    world.bus(d, hm(8, 14), gps=False)
    world.pack()
    rows = neon.execute(
        "SELECT arrived_at, monitored FROM stop_history('S', '92', '2026-10-01', '2026-11-01') ORDER BY 1"
    ).fetchall()
    midnight = sg_midnight(d)
    assert [(t.timestamp() - midnight, m) for t, m in rows] == [(hm(8, 4) * 60, True), (hm(8, 14) * 60, False)]


def test_schema_can_be_applied_again_with_data_in_place(neon, tmp_path):
    from conftest import SCHEMA

    world = World(neon, tmp_path, TUE)
    world.service_92()
    world.pack()
    before = world.wait()
    neon.execute(SCHEMA.read_text())  # daily.py does this every day
    assert world.wait() == before


# ---- Service days ----

@pytest.mark.parametrize(
    "first, last, cutoff",
    [
        pytest.param("05:30", "00:20", hm(2, 55), id="ends after midnight"),
        pytest.param("05:30", "23:30", hm(2, 30), id="ends before midnight"),
        pytest.param("06:50", "07:50", 0, id="morning peak only: not after its own buses"),
        pytest.param("23:30", "04:30", hm(12), id="night service, capped at noon"),
        pytest.param("00:15", "00:30", hm(12), id="one late trip belongs to the evening before"),
        pytest.param("00:58", "22:51", 0, id="odd timetable entry"),
    ],
)
def test_service_day_cutoffs(neon, first, last, cutoff):
    neon.execute(
        "INSERT INTO bus_routes (service_no, direction, stop_sequence, bus_stop_code, wd_first_bus, wd_last_bus)"
        " VALUES ('1', 1, 1, 'S', %s, %s)", (first, last),
    )
    assert neon.execute("SELECT cutoff_min FROM service_day_cutoffs").fetchone()[0] == cutoff


# ---- predict.py on the packed history ----

def test_load_services_agrees_with_typical_wait(neon, tmp_path):
    """The waits predict.py works from are the ones typical_wait counts, on untidy data."""
    import math
    import random
    from statistics import median

    from predict import load_services

    rng = random.Random(3)
    world = World(neon, tmp_path, TUE)
    for d in world.dates:
        for minute in range(hm(5, 30), hm(23, 31), 12):
            if rng.random() > 0.15:
                world.bus(d, minute + rng.uniform(-3, 5), gps=rng.random() > 0.1)
        if d.isoweekday() != 7:
            for minute in range(hm(22), hm(26), 20):
                world.bus(d, minute + rng.uniform(0, 5), service="N")
        start = rng.randrange(hm(5), hm(22))
        world.lose(d, start, start + rng.randrange(20), rng.choice([None, (0, 5000)]))
    world.pack()

    services = {s.service_no: s for s in load_services(neon, "S", TUE - timedelta(days=30))}
    assert set(services) == {"92", "N"}
    checked = 0
    for service_no, at, minute in [
        ("92", "08:00", hm(8)), ("92", "13:37", hm(13, 37)), ("92", "18:00", hm(18)), ("92", "23:10", hm(23, 10)),
        ("N", "22:30", hm(22, 30)), ("N", "00:30", hm(24, 30)),
    ]:
        for day_type in ("wd", "sat", "sun"):
            s = services[service_no]
            expected = world.wait(service_no, at, day_type)
            days = [d for n in range(1, 29) if s.day_type(d := TUE - timedelta(days=n)) == day_type and s.runs(day_type, minute)]
            waits = [w for d in days if (w := s.wait_on(d, minute)) is not None]
            assert (len(waits), waits.count(math.inf)) == (expected["days"], expected["days_no_bus"])
            if waits:
                assert median(min(w, 60) for w in waits) == pytest.approx(expected["median_wait_min"], abs=0.06)
                checked += 1
    assert checked == 16  # all but N on Sundays, when it doesn't run


@pytest.mark.parametrize("stop_codes, days", [("S,T", 19), ("T,U", 0)])
def test_history_from_a_few_stops(neon, tmp_path, stop_codes, days):
    # poller.py --stops only vouches for the stops it was given
    from predict import load_services, predict

    world = World(neon, tmp_path, TUE)
    world.stop_codes = stop_codes
    world.service_92()
    world.pack()
    assert world.wait()["days"] == days
    (service,) = load_services(neon, "S", TUE - timedelta(days=28), "92")
    prediction = predict(service, TUE, hm(8), until=MON)
    assert (prediction.days if prediction else 0) == days


def test_load_services_reads_frequencies_and_directions(neon):
    from predict import load_services

    neon.execute(
        "INSERT INTO bus_routes (service_no, direction, stop_sequence, bus_stop_code, wd_first_bus, wd_last_bus) VALUES"
        " ('7', 1, 1, 'S', '05:30', '23:30'), ('7', 2, 40, 'S', '06:30', '00:20'), ('8', 1, 1, 'S', '06:00', '23:00'),"
        " ('9', 1, 1, 'OTHER', '06:00', '23:00')"
    )
    neon.execute(
        "INSERT INTO bus_services (service_no, direction, am_peak_freq, am_offpeak_freq, pm_peak_freq, pm_offpeak_freq)"
        " VALUES ('7', 1, '08-12', '10-14', '08-10', '15'), ('7', 2, '06-08', '10-14', '08-10', '-')"
    )
    services = {s.service_no: s for s in load_services(neon, "S", MON)}
    assert set(services) == {"7", "8"}
    assert sorted(services["7"].times["wd"]) == [(330, 1410), (390, 1460)]
    assert (services["7"].headway(hm(8)), services["7"].headway(hm(20))) == (7, 15)
    assert services["8"].headway(hm(8)) is None
    assert [s.service_no for s in load_services(neon, "S", MON, "8")] == ["8"]
    assert load_services(neon, "S", MON, "NOPE") == []


def test_public_holidays_are_loaded(neon):
    holidays = {d for (d,) in neon.execute("SELECT holiday FROM public_holidays")}
    assert date(2026, 12, 25) in holidays
    # A holiday on a Sunday gives the Monday off, unless that's a holiday already
    for d in holidays:
        assert d.isoweekday() != 7 or d + timedelta(days=1) in holidays
