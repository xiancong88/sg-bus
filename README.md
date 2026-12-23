# sg-bus-history

Records when Singapore buses actually arrive at stops, and predicts from that what LTA's
live API can't: *if I'm at the stop at 8:00 next Monday, when will the bus come?*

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
- **`daily.py` is the only thing that writes to Neon**, once a day: it syncs LTA's stops,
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
  read as every bus arriving. So a stop that should have buses by the timetable isn't
  believed when it lists none: its last known buses are kept, and a gap of up to 5 minutes
  is bridged by the next good poll. When over half of those stops list none, it's an outage,
  whether you poll 5 stops or 5,000, and that time doesn't count as covered. A stop that
  stays empty for 5 minutes while the others are fine is believed.
- **Coverage:** every poll cycle is logged, and packed into Neon as periods of continuous
  polling, so analysis can tell "no bus came" from "the poller or the API was down".
- **Buses without live GPS** are kept, but apart: one was due, but its time is only the
  timetable's. They never count as a measured arrival or as a missing bus. The exception is
  a service's first stop, where LTA never has GPS but buses leave when they're scheduled to.
- **Packing:** each finished service day becomes one row per stop and service, with arrival
  times as 2-byte offsets (4-second resolution): about 4 bytes per arrival, ~9 MB a day,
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
                                                          # (run daily.py first, for the timetable)
python poller.py --dry-run                                # today's API call budget
python daily.py                                           # the daily job (systemd timer on the VM)
```

The daily job's steps also run on their own: `sync_static.py`, `load_ridership.py`
(`--file` for a downloaded `transport_node_bus_YYYYMM.zip`) and `pack_arrivals.py`.

## Predicting

```bash
python predict.py 11361 "2026-12-28 08:00"               # every service at the stop
python predict.py 11361 "2026-12-28 08:00" --service 92
```

```
Service  Next bus  Wait   8 days in 10    Based on
92       08:04     4 min  08:01 to 08:10  38 weekdays
14       08:07     7 min  08:01 to 08:17  only 3 weekdays, and LTA's every 14 min
```

(Made-up numbers, to show the format.) It looks at the last 8 weeks of days of the same
kind: weekdays, Saturdays, or Sundays and public holidays. "Next bus" is the middle of what
would have happened on those days, and "8 days in 10" leaves out the earliest and latest
tenth. LTA's published frequency counts as two extra days, so it dominates when there's
little history and fades as history builds up. Within the next half hour, LTA's live arrival
times are better.

Buses that end their trip at the stop are left out, as you can't board them. A service that
leaves in both directions gets a line for each, such as "131 to Bt Merah Int". Some loops
pass the same stop twice: "11 (pass 1)" is the way out and "11 (pass 2)" the way back.

**Check that it's worth using.** For a frequent service, history may not beat "half the gap
between buses" from LTA's published frequency. `backtest.py` predicts recent days from only
the history there was at the time, and says which was closer:

```bash
python backtest.py --stops 11361,11369    # or no --stops, for a sample of 50
```

It needs history to predict from and then at least 5 days to predict, so give it two to
three weeks. The way waits are combined was chosen on simulated buses; run this before
relying on it, and after changing it.

It doesn't know about school holidays, rain, roadworks or timetable changes, except as far
as they've already shown up in the last 8 weeks.

## Using the data

In Neon:

```sql
-- Typical wait at stop 11361 for service 92 if you arrive at 08:00 on a weekday,
-- from the days in the last 28 that the poller fully covered
SELECT * FROM typical_wait('11361', '92', '08:00', 'wd');

-- Where a service leaves in both directions that's the first bus either way. For one of them:
SELECT direction, destination_code FROM stop_passes WHERE bus_stop_code = '14389' AND service_no = '123';
SELECT * FROM typical_wait('14389', '123', '08:00', 'wd', p_direction => 1);

-- After midnight is still the evening before's service: 00:15 on Saturday night is 'sat'
SELECT * FROM typical_wait('11361', '92', '00:15', 'sat');

-- Every arrival in a time range; monitored = false for buses without live GPS
SELECT * FROM stop_history('11361', '92', now() - interval '7 days', now());

-- Public holidays run the Sunday timetable. 2026 and 2027 are built in (schema.sql); add
-- later years when the Ministry of Manpower announces them
INSERT INTO public_holidays VALUES ('2028-12-25', 'Christmas Day');
```

`typical_wait` returns `days` (how many days the answer is based on), `days_no_bus` (of
those, how many had no bus within the hour), the median and 90th percentile wait, and
`days_no_gps` (days left out because a bus without live GPS, or whose direction we can't
tell, came first). With `days` at 0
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
| `predict.py` | Predicts the next bus at a future date and time |
| `backtest.py` | Checks predictions against what happened, and against LTA's frequency |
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
the local store, packing and coverage, response parsing, the LTA data loads, predictions and
the backtest, without needing an API key.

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

Then run `daily.py`. The same goes for days packed before destinations were kept: where a
service calls at a stop in two directions, those days are left out. Outages before the upgrade stay in those 14 days, as they weren't logged.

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
- **Outages around the last bus can be missed when polling under 50 stops** (`--stops`). From
  15 minutes before a stop's last bus, an outage and the end of the night look the same, so
  the last bus can be recorded up to 2 minutes early.
- **If every stop you poll has the same gap in service** (say, only peak-hour services), the
  gap looks like an outage: it's left out of the history, with the last bus before it.
- **Coverage is for the poller as a whole,** not per stop: it doesn't notice one stop failing.
- **At a service's first stop the history is of scheduled times,** marked "of scheduled times"
  in predictions. LTA has no GPS there, so a bus that left late or never ran doesn't show.
  In a live check at interchanges one evening, 26 of 27 buses left within 3 minutes of their
  time, usually under a minute after it. But 6 left early, one by nearly 2 minutes, so be
  there a little before. `backtest.py` leaves these stops out, as there's nothing to check
  them against.
- **The second stop has the thinnest history.** Only about half the buses there have GPS when
  they arrive; from the third stop nearly all do.
- **Directions and loops rely on what LTA says about each bus:** its destination for the
  direction, and its visit number for which pass of a loop it's on.
  Services 358 and 382 run two loops from one terminus, with the same destination both ways,
  so where both call their predictions only have LTA's frequency to go on.
- **Restarts:** tracker state is in memory, so the first poll of each stop after a restart
  records no arrivals.
