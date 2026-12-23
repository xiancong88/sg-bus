from datetime import date, datetime

import pytest

from poller import SG, Intervals, Poller, Ridership, _union, active_stops, day_type

# Minutes after midnight. "A" runs 05:00-23:30 on weekdays; "N" is a night service
# 23:00 until 04:30 the next morning, weekdays only.
WINDOWS = {
    "wd": {"A": [(5 * 60, 23 * 60 + 30)], "N": [(23 * 60, 24 * 60 + 4 * 60 + 30)]},
    "sat": {"A": [(6 * 60, 23 * 60)]},
    "sun": {},
}


def sg(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=SG)


def test_day_type():
    # 2026-10-23 is a Friday
    assert [day_type(date(2026, 10, d)) for d in (23, 24, 25, 26)] == ["wd", "sat", "sun", "wd"]


@pytest.mark.parametrize(
    "now, expected",
    [
        pytest.param(sg(2026, 10, 26, 4, 59), [], id="Mon before first bus"),
        pytest.param(sg(2026, 10, 26, 5, 0), ["A"], id="Mon window opens"),
        pytest.param(sg(2026, 10, 26, 23, 15), ["A", "N"], id="Mon late evening"),
        pytest.param(sg(2026, 10, 27, 2, 0), ["N"], id="Tue 02:00 runs Mon night service"),
        pytest.param(sg(2026, 10, 24, 2, 0), ["N"], id="Sat 02:00 runs Fri night service"),
        pytest.param(sg(2026, 10, 25, 2, 0), [], id="Sun 02:00, Sat has no night service"),
    ],
)
def test_active_stops(now, expected):
    assert active_stops(WINDOWS, now) == expected


# ---- Polling intervals ----

RIDERSHIP = Ridership(
    [
        ("WEEKDAY", 8, "BUSY", 120.0),
        ("WEEKDAY", 14, "BUSY", 20.0),
        ("WEEKDAY", 8, "QUIET", 2.0),
        ("WEEKENDS/HOLIDAY", 8, "BUSY", 100.0),
    ]
)


@pytest.mark.parametrize(
    "stop, now, expected",
    [
        pytest.param("BUSY", sg(2026, 10, 26, 8, 30), 20, id="busy weekday peak"),
        pytest.param("BUSY", sg(2026, 10, 26, 14, 0), 60, id="busy stop, ordinary hour"),
        pytest.param("BUSY", sg(2026, 10, 26, 3, 0), 120, id="hour with no taps"),
        pytest.param("BUSY", sg(2026, 10, 25, 8, 30), 20, id="weekend uses weekend figures"),
        pytest.param("QUIET", sg(2026, 10, 26, 8, 30), 120, id="quiet stop"),
        pytest.param("NEW", sg(2026, 10, 26, 8, 30), 60, id="stop with no ridership data"),
    ],
)
def test_interval(stop, now, expected):
    assert RIDERSHIP.interval(stop, now, Intervals()) == expected


def test_fixed_interval_overrides_ridership():
    assert RIDERSHIP.interval("BUSY", sg(2026, 10, 26, 8, 30), Intervals(fixed=45)) == 45


# ---- API outage detection ----

def arrival_response(eta: str) -> list[dict]:
    return [{"ServiceNo": "7", "NextBus": {"EstimatedArrival": eta, "Monitored": 1, "VisitNumber": "1"}}]


class FakeClient:
    def __init__(self):
        self.responses: dict[str, list] = {}

    def get_bus_arrivals(self, stop):
        return self.responses[stop]


def poll_all(poller: Poller, client: FakeClient, stops, response) -> None:
    for s in stops:
        client.responses[s] = response
        assert poller.claim(s)
        poller.poll(s)


def imminent_eta() -> str:
    return datetime.now(SG).replace(microsecond=0).isoformat()


class Flushes:
    """Polls stops flush by flush and keeps what comes out for the local store."""

    def __init__(self, n_stops: int):
        self.client = FakeClient()
        self.poller = Poller(self.client, keep_raw=False)
        self.stops = [f"{i:05d}" for i in range(n_stops)]
        self.events: list[tuple] = []
        self.cycles: list[tuple[int, int]] = []  # (ok, failed)

    def flush(self, listed=(), empty=(), final=False):
        poll_all(self.poller, self.client, listed, arrival_response(imminent_eta()))
        poll_all(self.poller, self.client, empty, [])
        drained = self.poller.drain(final)
        self.events += drained.events
        self.cycles += [(ok, failed) for _, ok, failed in drained.cycles]


@pytest.mark.parametrize(
    "n_stops, n_emptied, expect_outage",
    [
        pytest.param(200, 200, True, id="every stop empties at once: outage"),
        pytest.param(200, 10, False, id="a few stops empty: end of night"),
        pytest.param(30, 30, False, id="too few stops to call it an outage"),
    ],
)
def test_outage_discards_arrivals_from_empty_responses(n_stops, n_emptied, expect_outage):
    f = Flushes(n_stops)
    f.flush(listed=f.stops)
    f.flush(empty=f.stops[:n_emptied], listed=f.stops[n_emptied:])
    assert f.events == []  # not yet: the next flush could still show it was an outage
    f.flush(final=True)
    assert len(f.events) == (0 if expect_outage else n_emptied)


def test_outage_starting_just_before_a_flush():
    f = Flushes(200)
    f.flush(listed=f.stops)
    # 20 stops is too few to notice in the flush it starts in
    f.flush(listed=f.stops[20:], empty=f.stops[:20])
    f.flush(empty=f.stops)
    f.flush(final=True)
    assert f.events == []


def test_outage_is_logged_as_failed_until_stops_list_buses_again():
    f = Flushes(200)
    f.flush(listed=f.stops)
    f.flush(listed=f.stops)
    f.flush(listed=f.stops)
    f.flush(empty=f.stops)
    f.flush(empty=f.stops)  # nothing newly empty here, but still an outage
    f.flush()  # and with no stops due
    f.flush(listed=f.stops[:20], empty=f.stops[20:])  # barely anything back
    f.flush(listed=f.stops)  # back; the first polls of this flush may still have been empty
    f.flush(listed=f.stops)
    # The night's last few buses go after it: a normal end of night, not another outage
    f.flush(empty=f.stops[:20], listed=f.stops[20:], final=True)
    good, out = (200, 0), (0, 200)
    # The flush before the first empty one is written off too: it may have started there
    assert f.cycles == [good, good, out, out, out, (0, 1), out, out, good, good]
    assert len(f.events) == 20


def test_outage_already_on_when_service_starts():
    f = Flushes(200)
    f.poller.stops_in_service = 0
    f.flush(empty=f.stops)  # half an hour before the first buses: nothing to list is normal
    f.flush(empty=f.stops)
    f.poller.stops_in_service = 150
    f.flush(empty=f.stops)
    f.flush(empty=f.stops)
    f.flush(listed=f.stops)
    f.flush(listed=f.stops, final=True)
    good, out = (200, 0), (0, 200)
    assert f.cycles == [good, out, out, out, out, good]


def test_cycle_where_polls_hang_is_not_logged():
    f = Flushes(3)
    assert f.poller.claim("00000")  # started, never finishes
    f.flush(final=True)
    assert f.cycles == []


def test_quiet_night_is_logged():
    f = Flushes(3)
    f.flush(final=True)
    assert f.cycles == [(0, 0)]


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(None, id="Services is null"),
        pytest.param([{"ServiceNo": "7", "NextBus": {"EstimatedArrival": "garbage"}}], id="unreadable ETA"),
        pytest.param([{"NextBus": {"EstimatedArrival": "2026-10-26T08:00:00+08:00"}}], id="no service number"),
    ],
)
def test_stop_survives_a_malformed_response(response):
    f = Flushes(1)
    f.flush(listed=f.stops)
    poll_all(f.poller, f.client, f.stops, response)
    drained = f.poller.drain()
    assert (drained.ok, drained.failed, drained.in_flight) == (0, 1, 0)
    assert "stop 00000" in drained.first_error
    # Polled again next time, and the bus listed before the bad response isn't lost
    f.flush(empty=f.stops, final=True)
    assert len(f.events) == 1


def test_previous_poll_still_running_is_not_repeated():
    poller = Poller(FakeClient(), keep_raw=False)
    assert poller.claim("11361")
    assert not poller.claim("11361")


def test_union_keeps_separate_spans_separate():
    # A late-night short trip (00:03-00:52, plus buffers) and the stop's main 05:30-23:30 service
    assert _union([(330 - 30, 1410 + 30), (3 - 30, 52 + 30)]) == [(-27, 82), (300, 1440)]
    assert _union([(300, 600), (500, 900), (900, 1000)]) == [(300, 1000)]


def test_late_short_trip_does_not_keep_stop_active_all_night():
    windows = {"wd": {"S": _union([(300, 1440), (-27, 82)])}, "sat": {}, "sun": {}}
    assert active_stops(windows, sg(2026, 10, 27, 0, 30)) == ["S"]
    assert active_stops(windows, sg(2026, 10, 27, 3, 30)) == []
