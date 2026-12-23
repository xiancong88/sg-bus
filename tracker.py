"""Infer bus arrivals from consecutive BusArrival polls of the same stop.

The API has no vehicle IDs, only up to three upcoming buses per service with
predicted arrival times. So we compare each poll with the previous one: buses
at the front of the queue that are no longer listed have passed the stop.
"""
from __future__ import annotations

from datetime import datetime, timedelta

# Polls further apart than this (overnight, outages) are too far apart to compare
MAX_GAP = timedelta(minutes=5)
# Two listings whose ETAs differ by this much or more can't be the same bus
MATCH_TOLERANCE = timedelta(minutes=5)
# How much better the match has to be, per bus, to conclude that buses have passed. Without
# it, two close buses that are both delayed look like one passing and a new one appearing.
DEPARTURE_PENALTY = timedelta(seconds=15)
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


def _departed(before: list[dict], after: list[dict], polled_at: datetime) -> int:
    """How many buses from the front of `before` have passed, given `after` is listed now.

    Tries each possible number, lining up the buses that would be left with the new list,
    and takes the one where their ETAs moved least. Comparing the whole queue rather than
    just its first bus is what tells a delay from a departure when buses run close together.
    """
    # Only buses that were due by now can have passed
    due = 0
    while due < len(before) and before[due]["estimated_arrival"] <= polled_at + PLAUSIBLE_SLACK:
        due += 1

    # If nothing lines up, the new list is all new buses and every due one has gone
    best_k, best_cost = due, MATCH_TOLERANCE
    for k in range(due + 1):
        left = before[k:]
        if not left:
            break
        moved = [min(abs(b["estimated_arrival"] - a["estimated_arrival"]), MATCH_TOLERANCE) for b, a in zip(left, after)]
        moved += [MATCH_TOLERANCE] * (len(left) - len(moved))  # still due, but no longer listed
        cost = sum(moved, timedelta()) / len(moved) + k * DEPARTURE_PENALTY
        if cost < best_cost:
            best_k, best_cost = k, cost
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
            for bus in before[: _departed(before, groups.get(key, []), polled_at)]:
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
