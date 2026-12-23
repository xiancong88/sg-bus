"""Folium map of live bus positions from flatten_arrivals() rows."""
from __future__ import annotations

import folium
from folium.features import DivIcon

SINGAPORE = (1.3521, 103.8198)
COLORS = ["blue", "red", "gray", "orange", "green", "purple", "indigo", "black", "deeppink"]

MARKER_HTML = """
<div style="
    font-size: 11pt; color: white; font-weight: bold;
    background-color: {color};
    border-radius: 50%; width: 36px; height: 36px;
    line-height: 36px; text-align: center;
    box-shadow: 0 0 4px rgba(0,0,0,0.4);
">{label}</div>
"""


def arrivals_map(rows: list[dict]) -> folium.Map:
    located = [r for r in rows if r["latitude"] and r["longitude"]]

    m = folium.Map(location=SINGAPORE, zoom_start=12, tiles="OpenStreetMap")

    # One colour per service, in the order the API returned them (cycles if > len(COLORS))
    services = list(dict.fromkeys(r["service_no"] for r in located))
    color_for = {s: COLORS[i % len(COLORS)] for i, s in enumerate(services)}

    for r in located:
        folium.Marker(
            location=[r["latitude"], r["longitude"]],
            icon=DivIcon(
                icon_size=(36, 36),
                icon_anchor=(18, 18),  # centre of the 36px circle
                html=MARKER_HTML.format(color=color_for[r["service_no"]], label=r["service_no"]),
            ),
            tooltip=f"{r['service_no']} · bus {r['slot']} · ETA {r['estimated_arrival']:%H:%M}",
        ).add_to(m)

    if located:
        m.fit_bounds([[r["latitude"], r["longitude"]] for r in located])
    return m


def load_positions(
    days: int = 7, service_no: str | None = None, precision: int = 4, local_db: str | None = None
) -> list[dict]:
    """GPS positions from the local store's raw snapshots (poller.py --raw), binned to
    `precision` decimal places (4 = ~11m). Run where the poller runs, or on a copy of its
    local store (`local_db`).

    The same bus is listed by every stop it's approaching and sits still at terminals,
    so binning collapses those repeats into one point with a count.
    """
    import time

    import local_store

    query = """
        SELECT service_no, round(latitude, :p), round(longitude, :p), count(*)
        FROM arrival_snapshots
        WHERE monitored = 1
          AND latitude IS NOT NULL
          AND polled_at > :since
          AND (:svc IS NULL OR service_no = :svc)
        GROUP BY 1, 2, 3
    """
    params = {"p": precision, "since": time.time() - days * 86400, "svc": service_no}
    return [
        {"service_no": svc, "latitude": lat, "longitude": lon, "sightings": n}
        for svc, lat, lon, n in local_store.connect(local_db).execute(query, params)
    ]


OVERPASS_URL = "https://overpass-api.de/api/interpreter"


def load_osm_routes(service_no: str, timeout: int = 60) -> list[dict]:
    """A service's mapped route from OpenStreetMap, one entry per direction or variant.

    Volunteer-mapped, so it can be missing, incomplete or out of date: it's the
    route as someone drew it, not where buses actually go.
    """
    import requests

    if not service_no.isalnum():  # it goes into the query text
        raise ValueError(f"unexpected service number {service_no!r}")
    query = f"""
        [out:json][timeout:{timeout}];
        area["ISO3166-1"="SG"][admin_level=2]->.sg;
        relation["type"="route"]["route"="bus"]["ref"="{service_no}"](area.sg);
        out geom;
    """
    response = requests.post(
        OVERPASS_URL,
        data={"data": query},
        headers={"User-Agent": "sg-bus-history/0.1"},  # Overpass asks clients to identify themselves
        timeout=timeout + 10,
    )
    response.raise_for_status()

    routes = []
    for rel in response.json().get("elements", []):
        tags = rel.get("tags", {})
        members = rel.get("members", [])
        routes.append(
            {
                "service_no": tags.get("ref", service_no),
                "name": tags.get("name") or f"{tags.get('from', '?')} → {tags.get('to', '?')}",
                "osm_id": rel["id"],
                # Ways aren't guaranteed to be ordered or consistently oriented, so keep them
                # as separate segments rather than stitching one line
                "lines": [
                    [(pt["lat"], pt["lon"]) for pt in m["geometry"]]
                    for m in members
                    if m["type"] == "way" and m.get("geometry")
                ],
                "stops": [
                    (m["lat"], m["lon"])
                    for m in members
                    if m["type"] == "node" and m.get("role", "").startswith(("stop", "platform")) and "lat" in m
                ],
            }
        )
    return routes


def positions_map(
    points: list[dict], stops: list[dict] | None = None, routes: list[dict] | None = None
) -> folium.Map:
    """Dots for every position a bus was seen at, one toggleable layer per service.

    `stops` (rows from bus_stops) are drawn on top as white circles for reference.
    `routes` (from load_osm_routes) are drawn as dashed lines, one layer per direction,
    so you can compare the mapped route with where buses were actually seen.
    """
    # Canvas rendering copes with tens of thousands of points; per-marker SVG doesn't
    m = folium.Map(location=SINGAPORE, zoom_start=12, tiles="OpenStreetMap", prefer_canvas=True)

    services = sorted({p["service_no"] for p in points} | {r["service_no"] for r in routes or []})
    color_for = {s: COLORS[i % len(COLORS)] for i, s in enumerate(services)}

    for r in routes or []:
        layer = folium.FeatureGroup(name=f"OSM {r['service_no']}: {r['name']}").add_to(m)
        folium.PolyLine(r["lines"], color=color_for[r["service_no"]], weight=2, opacity=0.4, dash_array="6 6").add_to(layer)

    layers = {s: folium.FeatureGroup(name=s).add_to(m) for s in sorted({p["service_no"] for p in points})}
    for p in points:
        folium.CircleMarker(
            location=[p["latitude"], p["longitude"]],
            radius=3,
            stroke=False,
            fill=True,
            fill_color=color_for[p["service_no"]],
            fill_opacity=0.5,  # overlapping dots on busy roads show up darker
        ).add_to(layers[p["service_no"]])

    for s in stops or []:
        # CircleMarker, not RegularPolygonMarker: the latter breaks under prefer_canvas
        folium.CircleMarker(
            location=[s["latitude"], s["longitude"]],
            radius=6,
            color="black",
            weight=1,
            fill_color="white",
            fill_opacity=1,
            tooltip=f"{s['bus_stop_code']} {s.get('description') or ''}",
        ).add_to(m)

    folium.LayerControl(collapsed=False).add_to(m)
    bounds = [[p["latitude"], p["longitude"]] for p in points]
    bounds += [list(pt) for r in routes or [] for line in r["lines"] for pt in line]
    if bounds:
        m.fit_bounds(bounds)
    return m
