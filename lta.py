"""Thin client for LTA DataMall (https://datamall.lta.gov.sg)."""
from __future__ import annotations

import os
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_BASE_URL = "https://datamall2.mytransport.sg/ltaodataservice"
ARRIVAL_SLOTS = ("NextBus", "NextBus2", "NextBus3")


class LTADataMall:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 10,
        pool_size: int = 10,  # raise to match the thread count when calling from many threads
    ):
        self.api_key = api_key or os.environ.get("LTA_API_KEY")
        if not self.api_key:
            raise ValueError("No API key: pass api_key or set LTA_API_KEY")
        self.base_url = (base_url or os.environ.get("LTA_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout

        self.session = requests.Session()
        self.session.headers.update({"AccountKey": self.api_key, "accept": "application/json"})
        # Retry transient failures with backoff - matters once this runs unattended every minute
        retry = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",),
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=pool_size))

    def get(self, endpoint: str, params: dict | None = None) -> dict:
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        response = self.session.get(url, params=params, timeout=self.timeout)
        response.raise_for_status()
        return response.json() if response.text.strip() else {}

    def get_all(self, endpoint: str, params: dict | None = None, key: str = "value") -> list:
        """Paginate through datasets that cap results per call (500) using $skip."""
        records: list = []
        page_size = None
        while True:
            page = self.get(endpoint, {**(params or {}), "$skip": len(records)}).get(key, [])
            records.extend(page)
            page_size = page_size or len(page)
            # A short (or empty) page means we've reached the end
            if not page or len(page) < page_size:
                return records

    # ---- Endpoint wrappers ----

    def get_bus_stops(self) -> list:
        return self.get_all("BusStops")

    def get_bus_routes(self) -> list:
        return self.get_all("BusRoutes")

    def get_bus_services(self, service_no: str | None = None) -> list:
        # The endpoint has no server-side filter, so filter client-side
        services = self.get_all("BusServices")
        if service_no:
            services = [s for s in services if s["ServiceNo"] == service_no]
        return services

    def get_bus_arrivals(self, stop_code: str, service_no: str | None = None) -> list:
        params = {"BusStopCode": stop_code}
        if service_no:
            params["ServiceNo"] = service_no
        return self.get("v3/BusArrival", params).get("Services", [])

    def get_arrival_rows(self, stop_code: str) -> list[dict]:
        return flatten_arrivals(stop_code, self.get_bus_arrivals(stop_code))


def _coord(value) -> float | None:
    """LTA sends coordinates as strings; empty or 0 means 'no position'."""
    try:
        return float(value) or None
    except (TypeError, ValueError):
        return None


def flatten_arrivals(stop_code: str, services: list, polled_at: datetime | None = None) -> list[dict]:
    """Turn a BusArrival response into one flat row per upcoming bus.

    This is the shape you'd insert into Postgres, load into a DataFrame, or plot.
    """
    polled_at = polled_at or datetime.now(timezone.utc)
    rows = []
    for svc in services:
        for slot, key in enumerate(ARRIVAL_SLOTS, start=1):
            bus = svc.get(key) or {}
            eta = bus.get("EstimatedArrival")
            if not eta:
                continue  # no bus in this slot
            rows.append(
                {
                    "polled_at": polled_at,
                    "bus_stop_code": stop_code,
                    "service_no": svc["ServiceNo"],
                    "operator": svc.get("Operator"),
                    "slot": slot,
                    "estimated_arrival": datetime.fromisoformat(eta),
                    # 1 = live GPS estimate, 0 = based on schedule only
                    "monitored": bus.get("Monitored") == 1,
                    "latitude": _coord(bus.get("Latitude")),
                    "longitude": _coord(bus.get("Longitude")),
                    "visit_number": int(bus.get("VisitNumber") or 1),
                    "origin_code": bus.get("OriginCode"),
                    "destination_code": bus.get("DestinationCode"),
                    "load": bus.get("Load"),
                    "feature": bus.get("Feature"),
                    "bus_type": bus.get("Type"),
                }
            )
    return rows
