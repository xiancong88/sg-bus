from datetime import datetime, timezone

import pytest

from lta import LTADataMall, _coord, flatten_arrivals


@pytest.mark.parametrize("value, expected", [("1.3", 1.3), ("0.0", None), ("", None), (None, None), ("x", None)])
def test_coord(value, expected):
    assert _coord(value) == expected


def test_flatten_arrivals_skips_empty_slots():
    services = [
        {
            "ServiceNo": "7",
            "Operator": "SBST",
            "NextBus": {
                "EstimatedArrival": "2026-10-26T08:01:00+08:00",
                "Monitored": 1,
                "Latitude": "1.30",
                "Longitude": "103.85",
                "VisitNumber": "1",
                "DestinationCode": "2",
            },
            "NextBus2": {"EstimatedArrival": "", "Latitude": "0.0", "Longitude": "0.0"},
            "NextBus3": {},
        }
    ]
    polled_at = datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc)
    (row,) = flatten_arrivals("11361", services, polled_at)
    assert row["service_no"] == "7"
    assert row["slot"] == 1
    assert row["monitored"] is True
    assert row["estimated_arrival"] == datetime.fromisoformat("2026-10-26T08:01:00+08:00")
    assert row["polled_at"] == polled_at


def test_get_all_pages_until_short_page(monkeypatch):
    pages = {0: list(range(500)), 500: list(range(500)), 1000: list(range(123))}
    client = LTADataMall(api_key="x")
    monkeypatch.setattr(client, "get", lambda endpoint, params: {"value": pages[params["$skip"]]})
    assert len(client.get_all("BusStops")) == 1123


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("LTA_API_KEY", raising=False)
    with pytest.raises(ValueError):
        LTADataMall()
