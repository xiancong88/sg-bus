# sg-bus-history

Records when Singapore buses actually arrive at stops, so you can answer questions LTA's
live API can't: *if I'm at the stop at 8:00 tomorrow, how long will I wait?*

It polls [LTA DataMall](https://datamall.lta.gov.sg)'s Bus Arrival API for every stop in
service, works out from consecutive polls when each bus passed, and keeps that history in
Postgres. It's built to run on free tiers: an Oracle Cloud Always Free VM for the poller
and [Neon](https://neon.tech)'s free plan for the database. See [DEPLOY.md](DEPLOY.md).

## How it works

```
                 ┌──────────── VM ────────────┐            ┌──────── Neon ────────┐
poller.py        │ LTA ─▶ tracker ─▶ local    │            │                      │
  (always on)    │                  SQLite    │            │                      │
                 │                  store     │            │                      │
daily.py         │  arrivals, coverage ───────┼── pack ──▶ │ daily_arrivals       │
  (04:30 daily)  │  timetable, ridership ◀────┼─ cache ─── │ bus_routes, ridership│
                 │  LTA static data ──────────┼─────────▶  │ bus_stops, services  │
                 └────────────────────────────┘            └──────────────────────┘
```

- **The poller never touches Neon.** It writes arrivals, poll coverage and (optionally) raw
  API rows to a local SQLite file, and reads its timetable and ridership from a local cache.
- **`daily.py` is the only thing that touches Neon**, once a day: it syncs LTA's stops,
  services and routes, loads new monthly ridership, refreshes the poller's cache, and packs
  each finished day into `daily_arrivals`. Neon's compute wakes for a few minutes a day,
  well inside the free plan's 100 CU-hours a month.
- **Which stops to poll:** each stop from 30 minutes before its first bus to 30 minutes after
  its last, from the timetable (weekday / Saturday / Sunday, including services past midnight).
- **How often:** by the stop's average tap-ins in that hour, from LTA's monthly passenger
  volume: every 20 seconds at 85+ tap-ins/hour, every 2 minutes under 12, otherwise every
  minute. LTA updates arrival data every 20 seconds, so faster than that only repeats data.
  On September 2026 ridership and the real timetable this is ~6.0M calls a weekday and
  ~5.5M at weekends, the same budget as polling everything every minute, but riders see
  data about 19 seconds old on average instead of 30. Tune with `--fast-min-tap-ins` /
  `--slow-max-tap-ins`, or set one rate for every stop with `--interval`.
- **Working out arrivals:** the API has no vehicle IDs, only up to three predicted arrivals per
  service. Each poll's list is lined up with the previous one; buses missing from the front
  have passed. The arrival time is LTA's last prediction, clamped to between the two polls.
- **API outages:** during maintenance the API returns nothing for every stop, which would
  read as every bus arriving. When many stops go empty at once, or none list a bus while
  the timetable says dozens should, those arrivals are discarded and the cycles are logged
  as failed until stops list buses again.
- **Coverage:** every poll cycle is logged, and packed into Neon as periods of continuous
  polling, so analysis can tell "no bus came" from "the poller or the API was down".
- **Buses without live GPS** are kept, but apart: one was due, but its time is only the
  timetable's. They never count as a measured arrival or as a missing bus.
- **Packing:** each finished service day becomes one row per stop and service, with arrival
  times as 2-byte offsets (4-second resolution): about 3.6 bytes per arrival, ~9 MB a day,
  so ~100 days of history per GB; buses without GPS add to that. A service day ends halfway
  through the overnight gap between its last and first bus (02:55 for a 00:20 last bus), so
  late-night buses stay with their own day. Days are packed two days later; detail stays on
  the VM for 14 days.

## Setup

See [DEPLOY.md](DEPLOY.md) for the VM. Locally:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # then fill in your LTA key and Neon connection string
set -a && source .env && set +a
python daily.py           # creates the Neon schema, loads LTA data, fills the local cache
python poller.py --dry-run
```

## Running

```bash
python poller.py                                          # every stop, on the timetable
python poller.py --stops 11361,11369 --raw --interval 20  # a few stops, keeping raw API rows
python poller.py --dry-run                                # today's API call budget
python daily.py                                           # the daily job (systemd timer on the VM)
```

The daily job's steps also run on their own: `sync_static.py`, `load_ridership.py`
(`--file` for a downloaded `transport_node_bus_YYYYMM.zip`) and `pack_arrivals.py`.

## Using the data

In Neon:

```sql
-- Typical wait at stop 11361 for service 92 if you arrive at 08:00 on a weekday,
-- from the days in the last 28 that the poller fully covered
SELECT * FROM typical_wait('11361', '92', '08:00', 'wd');

-- After midnight is still the evening before's service: 00:15 on Saturday night is 'sat'
SELECT * FROM typical_wait('11361', '92', '00:15', 'sat');

-- Every arrival in a time range; monitored = false for buses without live GPS
SELECT * FROM stop_history('11361', '92', now() - interval '7 days', now());

-- Public holidays run the Sunday timetable; add them so they're counted that way
INSERT INTO public_holidays VALUES ('2026-12-25', 'Christmas Day');
```

`typical_wait` returns `days` (how many days the answer is based on), `days_no_bus` (of
those, how many had no bus within the hour), the median and 90th percentile wait, and
`days_no_gps` (days left out because a bus without live GPS was due first). With `days` at 0
the waits are NULL: there's no history yet, or the timetable has no such service at that
stop and time. Look at `days` before trusting the 90th percentile: four weeks has only
four Saturdays.

History in Neon runs two days behind; the most recent days are on the VM until packed.

Maps, from Python:

```python
from lta import LTADataMall
from bus_map import arrivals_map, load_positions, load_osm_routes, positions_map

arrivals_map(LTADataMall().get_arrival_rows("11361"))      # buses heading to a stop now

positions_map(                                              # where buses have been seen (needs --raw;
    load_positions(service_no="92"),                        # run on the VM or a copy of its local store)
    routes=load_osm_routes("92"),                           # vs the route mapped in OpenStreetMap
)
```

## Files

| File | What it does |
|---|---|
| `poller.py` | The always-on poller |
| `tracker.py` | Works out arrivals from consecutive polls of a stop |
| `local_store.py` | The poller's local SQLite store and reference-data cache |
| `daily.py` | The daily job: everything that touches Neon |
| `sync_static.py` | LTA stops, services and routes into Neon |
| `load_ridership.py` | Monthly passenger volume by stop and hour, for polling intervals |
| `pack_arrivals.py` | Packs finished days into Neon, prunes the local store |
| `lta.py` | LTA DataMall client and response parsing |
| `bus_map.py` | Folium maps: live buses, seen positions, OpenStreetMap routes |
| `schema.sql` | Neon tables, views and SQL functions |
| `deploy/` | systemd units for the poller and the daily job |

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests cover the arrival logic, scheduling and polling intervals, outage detection,
the local store, packing and coverage, response parsing and the LTA data loads, without
needing an API key.

The SQL functions need a real Postgres, and **those tests are skipped without one**. Run
them after any change to `schema.sql` or `pack_arrivals.py`. They work in a temporary schema
and never use `DATABASE_URL`:

```bash
docker run -d --rm --name sg-bus-test -p 5433:5432 -e POSTGRES_PASSWORD=test postgres:16
TEST_DATABASE_URL=postgresql://postgres:test@localhost:5433/postgres pytest
docker stop sg-bus-test
```

## Upgrading from before outages and buses without GPS were recorded

`daily.py` updates the Neon schema by itself. But days packed by the older version still
count outages and buses without GPS as "no bus came", and that can't be corrected in place.
To drop them, and pack again what's still on the VM (the last 14 days):

```sql
TRUNCATE daily_arrivals, packed_days, poller_coverage;
```

Then run `daily.py`. Outages before the upgrade stay in those 14 days, as they weren't logged.

## Upgrading from the version that wrote arrivals to Neon

Arrivals and poll cycles no longer live in Neon, and `daily_arrivals` changed shape. This
deletes any arrival history already in Neon:

```sql
DROP VIEW IF EXISTS arrivals;
DROP TABLE IF EXISTS arrival_events, arrival_snapshots, poller_cycles, daily_arrivals, packed_days;
DROP FUNCTION IF EXISTS pack_service_day(date);
```

Then run `daily.py` to create the new tables.

## Things to know

- **API limits:** LTA's [terms](https://datamall.lta.gov.sg/content/datamall/en/api-terms-of-service.html)
  set a threshold of 10 million calls a day, which LTA can change without notice. The default
  intervals use about 6 million on a weekday; check with `--dry-run` after each monthly
  ridership load, and leave headroom for retries and any live calls your app makes. Also check
  the terms on storing and redistributing data before building anything public on it.
- **Neon storage:** ~100 days of history fit in the free plan's 1 GB. Plan to archive or
  thin out older months before then.
- **Arrival inference is an estimate.** A bus missing from one response by glitch can be
  counted as an arrival, and buses under a minute apart can be confused. Validate with
  `--raw` on a few stops before trusting it.
- **Outages can be missed when polling under 50 stops** (`--stops`), as there are too few to
  tell one from the last buses of the night, or when they last only a few seconds.
- **Coverage is for the poller as a whole,** not per stop: it doesn't notice one stop failing.
- **Directions are mixed** where a service calls at the same stop both ways, mostly at
  interchanges: `daily_arrivals` doesn't keep the destination.
- **Restarts:** tracker state is in memory, so the first poll of each stop after a restart
  records no arrivals.
