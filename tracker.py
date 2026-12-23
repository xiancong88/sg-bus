"""Infer bus arrivals from consecutive BusArrival polls of the same stop.

The API has no vehicle IDs, only up to three upcoming buses per service with
predicted arrival times. So we compare each poll with the previous one: buses
at the front of the queue that are no longer listed have passed the stop.
"""
from __future__ import annotations

from datetime import datetime, timedelta

# Polls further apart than this (overnight, outages) are too far apart to compare
MAX_GAP = timedelta(minutes=5)
# The new first bus is matched to the previously listed bus with the closest ETA,
# if one is within this; otherwise it's a newly listed bus and every old one has gone
MATCH_TOLERANCE = timedelta(minutes=5)
# A vanished bus whose ETA was still this far in the future can't have arrived;
# it's a glitch in the API response, so don't record it
PLAUSIBLE_SLACK = timedelta(minutes=2)

# Buses are queued per (service, destination, visit): a loop service passes some
# stops twice, and the two passes are separate queues.
GroupKey = tuple


def _group(rows: list[dict]) -> dict[GroupKey, list[dict]]:
    groups: dict[GroupKey, list[dict]] = {}
    for row in rows:  # flatten_arrivals rows are already in ETA order per service
        key = (row["service_no"], row["destination_code"], row["visit_number"])
        groups.setdefault(key, []).append(row)
    return groups


def _departed(before: list[dict], after: list[dict]) -> int:
    """How many buses from the front of `before` are no longer listed in `after`."""
    if not after:
        return len(before)
    first = after[0]["estimated_arrival"]
    best_k, best_diff = len(before), MATCH_TOLERANCE
    for k, bus in enumerate(before):
        diff = abs(first - bus["estimated_arrival"])
        if diff < best_diff:
            best_k, best_diff = k, diff
    return best_k


class ArrivalTracker:
    def __init__(self) -> None:
        # stop code -> (polled_at, grouped rows) from the stop's previous poll
        self._last: dict[str, tuple[datetime, dict[GroupKey, list[dict]]]] = {}

    def has_buses(self, stop_code: str) -> bool:
        """Whether the stop's previous poll listed any buses."""
        previous = self._last.get(stop_code)
        return previous is not None and any(previous[1].values())

    def update(self, stop_code: str, rows: list[dict], polled_at: datetime) -> list[dict]:
        """Record one poll of a stop and return the arrivals since its previous poll."""
        groups = _group(rows)
        previous = self._last.get(stop_code)
        self._last[stop_code] = (polled_at, groups)
        if previous is None or polled_at - previous[0] > MAX_GAP:
            return []

        last_seen_at, last_groups = previous
        events = []
        for key, before in last_groups.items():
            for bus in before[: _departed(before, groups.get(key, []))]:
                if bus["estimated_arrival"] > polled_at + PLAUSIBLE_SLACK:
                    continue
                events.append(
                    {
                        "bus_stop_code": stop_code,
                        "service_no": bus["service_no"],
                        "destination_code": bus["destination_code"],
                        "visit_number": bus["visit_number"],
                        "last_eta": bus["estimated_arrival"],
                        "last_seen_at": last_seen_at,
                        "gone_at": polled_at,
                        "monitored": bus["monitored"],
                    }
                )
        return events
