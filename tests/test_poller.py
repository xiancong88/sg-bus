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


@pytest.mark.parametrize(
    "n_stops, n_emptied, expect_outage",
    [
        pytest.param(200, 200, True, id="every stop empties at once: outage"),
        pytest.param(200, 10, False, id="a few stops empty: end of night"),
        pytest.param(30, 30, False, id="too few stops to call it an outage"),
    ],
)
def test_outage_discards_arrivals_from_empty_responses(n_stops, n_emptied, expect_outage):
    client = FakeClient()
    poller = Poller(client, keep_raw=False)
    stops = [f"{i:05d}" for i in range(n_stops)]
    poll_all(poller, client, stops, arrival_response(imminent_eta()))
    poller.drain()

    poll_all(poller, client, stops[:n_emptied], [])
    events, *_ = poller.drain()
    assert len(events) == (0 if expect_outage else n_emptied)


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
