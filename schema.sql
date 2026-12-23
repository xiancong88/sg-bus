-- Neon schema. Run at the start of daily.py (and the standalone scripts), so everything
-- here must be idempotent. Only daily.py writes to Neon, once a day, so the free tier's
-- compute sleeps the rest of the time; the poller writes to its local store instead.

-- ---- Static reference data, fully replaced by sync_static.py each day ----
-- No foreign keys between these: LTA's datasets aren't guaranteed to be
-- mutually consistent, and one dangling stop code shouldn't fail the whole sync.

CREATE TABLE IF NOT EXISTS bus_stops (
    bus_stop_code text PRIMARY KEY,
    road_name     text,
    description   text,
    latitude      double precision,
    longitude     double precision
);

CREATE TABLE IF NOT EXISTS bus_services (
    service_no       text,
    direction        smallint,
    operator         text,
    category         text,
    origin_code      text,
    destination_code text,
    am_peak_freq     text,  -- minutes, e.g. '08-12'
    am_offpeak_freq  text,
    pm_peak_freq     text,
    pm_offpeak_freq  text,
    loop_desc        text,
    PRIMARY KEY (service_no, direction)
);

CREATE TABLE IF NOT EXISTS bus_routes (
    service_no    text,
    direction     smallint,
    stop_sequence smallint,
    operator      text,
    bus_stop_code text,
    distance_km   real,
    -- Local SG time. A last bus earlier than the first bus (e.g. 00:30) is after midnight.
    wd_first_bus  time,
    wd_last_bus   time,
    sat_first_bus time,
    sat_last_bus  time,
    sun_first_bus time,
    sun_last_bus  time,
    PRIMARY KEY (service_no, direction, stop_sequence)
);

CREATE INDEX IF NOT EXISTS bus_routes_stop_idx ON bus_routes (bus_stop_code);

-- LTA's monthly passenger volume by stop and hour, loaded by load_ridership.py (latest
-- month only). The poller polls stops more often in hours with more tap-ins.
CREATE TABLE IF NOT EXISTS bus_stop_ridership (
    day_type      text,     -- LTA's labels: 'WEEKDAY' or 'WEEKENDS/HOLIDAY'
    hour          smallint, -- 0-23, local time
    bus_stop_code text,
    year_month    text NOT NULL,  -- e.g. '2026-09'
    tap_in        int  NOT NULL,  -- totals for the whole month
    tap_out       int  NOT NULL,
    days          int  NOT NULL,  -- days of this day_type in the month, to get per-day averages
    PRIMARY KEY (day_type, hour, bus_stop_code)
);

-- Fill in yourself (e.g. from data.gov.sg). Buses run the Sunday timetable on these.
CREATE TABLE IF NOT EXISTS public_holidays (
    holiday date PRIMARY KEY,
    name    text
);

-- ---- Arrival history, packed by pack_arrivals.py from the poller's local store ----

-- When a service day ends at a stop: halfway through the overnight gap between its last
-- bus and the next first bus, in minutes after midnight. A normal service (last 00:20,
-- first 05:30) cuts at 02:55; a night service (first 23:30, last 04:30) at 14:00, capped
-- at 12:00 so a service day's arrivals always fit daily_arrivals' offsets.
-- Arrivals before the cutoff belong to the previous day's service.
CREATE OR REPLACE VIEW service_day_cutoffs AS
WITH times AS (
    SELECT bus_stop_code, service_no,
           extract(epoch FROM f)::int / 60 AS first_min,
           extract(epoch FROM l)::int / 60 + CASE WHEN l < f THEN 1440 ELSE 0 END AS last_min
    FROM bus_routes,
         LATERAL (VALUES (wd_first_bus, wd_last_bus),
                         (sat_first_bus, sat_last_bus),
                         (sun_first_bus, sun_last_bus)) v(f, l)
    WHERE f IS NOT NULL AND l IS NOT NULL
)
SELECT bus_stop_code, service_no,
       least(((max(last_min) + min(first_min) + 1440) / 2) % 1440, 720) AS cutoff_min
FROM times
GROUP BY 1, 2;

-- One row per stop, service, visit and service day: about 3 bytes per arrival. Only
-- arrivals with live GPS predictions are packed.
CREATE TABLE IF NOT EXISTS daily_arrivals (
    bus_stop_code   text,
    service_no      text,
    visit_number    smallint,  -- 2 = second pass of a loop service
    service_date    date,
    -- Estimated arrival times in 4-second units after midnight (SG) of service_date, in
    -- order. smallint holds up to 36.4 hours: a 00:20 last bus is 21900 (87600 s / 4).
    arrival_offsets smallint[] NOT NULL,
    PRIMARY KEY (bus_stop_code, service_no, visit_number, service_date)
);

CREATE TABLE IF NOT EXISTS packed_days (
    service_date date PRIMARY KEY,
    packed_at    timestamptz NOT NULL DEFAULT now(),
    rows_packed  int NOT NULL,
    arrivals     int NOT NULL
);

-- Periods the poller was running with no gap over 5 minutes (the tracker's MAX_GAP),
-- already widened by those 5 minutes at each end. Lets analysis tell "no bus came" from
-- "the poller wasn't running".
CREATE TABLE IF NOT EXISTS poller_coverage (
    covered_from timestamptz NOT NULL,
    covered_to   timestamptz NOT NULL,
    stop_codes   text[]  -- NULL = every stop in service (normal run); else poller.py --stops
);
CREATE INDEX IF NOT EXISTS poller_coverage_to_idx ON poller_coverage (covered_to);

-- Was stop p_stop polled throughout [p_from, p_to]?
CREATE OR REPLACE FUNCTION poller_covered(p_stop text, p_from timestamptz, p_to timestamptz)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM poller_coverage
        WHERE covered_from <= p_from
          AND covered_to >= p_to
          AND (stop_codes IS NULL OR p_stop = ANY (stop_codes))
    )
$$;

-- Every packed arrival of p_service at p_stop in [p_from, p_to). History lags real time
-- by a couple of days: recent days are on the poller's machine until they're packed.
CREATE OR REPLACE FUNCTION stop_history(p_stop text, p_service text, p_from timestamptz, p_to timestamptz)
RETURNS TABLE (arrived_at timestamptz, visit_number smallint) LANGUAGE sql STABLE AS $$
    SELECT a.arrived_at, a.visit_number
    FROM (
        SELECT (d.service_date::timestamp + make_interval(secs => 4 * o)) AT TIME ZONE 'Asia/Singapore' AS arrived_at,
               d.visit_number
        FROM daily_arrivals d, unnest(d.arrival_offsets) o
        WHERE d.bus_stop_code = p_stop
          AND d.service_no = p_service
          AND d.service_date BETWEEN (p_from AT TIME ZONE 'Asia/Singapore')::date - 1
                                 AND (p_to AT TIME ZONE 'Asia/Singapore')::date
    ) a
    WHERE a.arrived_at >= p_from AND a.arrived_at < p_to
$$;

-- If you reach p_stop at p_at (Singapore time) on a p_day_type day ('wd', 'sat' or 'sun';
-- public holidays count as 'sun'), how long do you wait for p_service? Looks back
-- p_days days, skipping days the poller didn't fully cover. A covered day with no bus
-- within p_horizon counts in days_no_bus and as a p_horizon wait in the percentiles.
--   SELECT * FROM typical_wait('11361', '92', '08:00', 'wd');
CREATE OR REPLACE FUNCTION typical_wait(
    p_stop     text,
    p_service  text,
    p_at       time,
    p_day_type text,
    p_days     int      DEFAULT 28,
    p_horizon  interval DEFAULT '60 minutes'
)
RETURNS TABLE (days int, days_no_bus int, median_wait_min numeric, p90_wait_min numeric)
LANGUAGE sql STABLE AS $$
    WITH dates AS (
        SELECT d::date AS d, (d::date + p_at) AT TIME ZONE 'Asia/Singapore' AS t0
        FROM generate_series(
            (now() AT TIME ZONE 'Asia/Singapore')::date - p_days,
            (now() AT TIME ZONE 'Asia/Singapore')::date - 1,
            interval '1 day'
        ) AS d
        WHERE CASE
                  WHEN EXISTS (SELECT 1 FROM public_holidays h WHERE h.holiday = d::date) THEN 'sun'
                  WHEN extract(isodow FROM d) = 6 THEN 'sat'
                  WHEN extract(isodow FROM d) = 7 THEN 'sun'
                  ELSE 'wd'
              END = p_day_type
    ),
    history AS (
        SELECT h.arrived_at
        FROM stop_history(p_stop, p_service,
                          (SELECT min(t0) FROM dates), (SELECT max(t0) FROM dates) + p_horizon) h
    ),
    waits AS (
        SELECT (SELECT min(h.arrived_at) - c.t0
                FROM history h
                WHERE h.arrived_at >= c.t0 AND h.arrived_at < c.t0 + p_horizon) AS wait
        FROM dates c
        WHERE poller_covered(p_stop, c.t0 - interval '5 minutes', c.t0 + p_horizon)
    )
    SELECT count(*)::int,
           count(*) FILTER (WHERE wait IS NULL)::int,
           round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM coalesce(wait, p_horizon)) / 60)::numeric, 1),
           round(percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM coalesce(wait, p_horizon)) / 60)::numeric, 1)
    FROM waits
$$;
