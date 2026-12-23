from datetime import datetime, timedelta, timezone

import pytest

from tracker import ArrivalTracker

T0 = datetime(2026, 10, 26, 8, 0, tzinfo=timezone.utc)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def bus(eta: float, service="7", dest="A", visit=1, monitored=True) -> dict:
    return {
        "service_no": service,
        "destination_code": dest,
        "visit_number": visit,
        "estimated_arrival": at(eta),
        "monitored": monitored,
    }


def run(polls) -> list[tuple]:
    """Feed (minute, rows) polls for one stop; return (service, visit, last_eta minute) per arrival."""
    tracker, events = ArrivalTracker(), []
    for minute, rows in polls:
        events += tracker.update("S", rows, at(minute))
    return [(e["service_no"], e["visit_number"], (e["last_eta"] - T0).total_seconds() / 60) for e in events]


@pytest.mark.parametrize(
    "polls, expected",
    [
        pytest.param([(0, [bus(0.5), bus(10), bus(20)]), (1, [bus(10), bus(20), bus(30)])], [("7", 1, 0.5)], id="first bus passes"),
        pytest.param([(0, [bus(5), bus(15)]), (1, [bus(7), bus(15)])], [], id="eta drifts, same bus"),
        pytest.param([(0, [bus(0.2), bus(0.8), bus(10)]), (1, [bus(10)])], [("7", 1, 0.2), ("7", 1, 0.8)], id="two pass in one gap"),
        pytest.param([(0, [bus(0.5)]), (1, [])], [("7", 1, 0.5)], id="last bus of night"),
        pytest.param([(0, [bus(15)]), (1, [])], [], id="far bus vanishing is a glitch"),
        pytest.param([(0, [bus(0.5)]), (1, [bus(12)])], [("7", 1, 0.5)], id="old bus gone, new bus listed"),
        pytest.param([(0, [bus(0.5), bus(10)]), (7, [bus(10)])], [], id="gap too long to compare"),
        pytest.param([(0, [bus(1), bus(3), bus(14)]), (1, [bus(2.1), bus(4.1), bus(14.5)])], [], id="two close buses both delayed"),
        pytest.param([(0, [bus(1), bus(3)]), (1, [bus(2.1), bus(4.1)])], [], id="two close buses both delayed, no third"),
        pytest.param([(0, [bus(0.5), bus(2.5), bus(14)]), (1, [bus(2.7), bus(14), bus(25)])], [("7", 1, 0.5)], id="first of two close buses passes"),
        pytest.param([(0, [bus(0.5), bus(2.5)]), (1, [bus(2.1)])], [("7", 1, 0.5)], id="one of two close buses left"),
        pytest.param([(0, [bus(1), bus(10), bus(20)]), (1, [bus(1.2), bus(25), bus(35)])], [], id="later bus cancelled"),
        pytest.param([(0, [bus(1), bus(10), bus(20)]), (1, [bus(1), bus(10)])], [], id="last bus drops off the list"),
        pytest.param(
            [(0, [bus(0.5, visit=1), bus(3, visit=2)]), (1, [bus(3, visit=2), bus(9, visit=1)])],
            [("7", 1, 0.5)],
            id="loop visits tracked separately",
        ),
        pytest.param(
            [(0, [bus(0.5), bus(2, service="14")]), (1, [bus(10), bus(2, service="14")])],
            [("7", 1, 0.5)],
            id="services independent",
        ),
    ],
)
def test_arrivals(polls, expected):
    assert run(polls) == expected


def test_first_poll_of_a_stop_records_nothing():
    assert ArrivalTracker().update("S", [bus(0.5)], at(0)) == []


def test_event_carries_poll_window_and_monitored_flag():
    tracker = ArrivalTracker()
    tracker.update("S", [bus(0.5, monitored=False)], at(0))
    (event,) = tracker.update("S", [], at(1))
    assert event["last_seen_at"] == at(0)
    assert event["gone_at"] == at(1)
    assert event["monitored"] is False
