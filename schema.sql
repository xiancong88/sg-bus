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

-- Buses run the Sunday timetable on these. From the Ministry of Manpower's list, including
-- the Monday off when a holiday falls on a Sunday; add each new year when it's announced.
CREATE TABLE IF NOT EXISTS public_holidays (
    holiday date PRIMARY KEY,
    name    text
);
INSERT INTO public_holidays VALUES
    ('2026-01-01', 'New Year''s Day'),
    ('2026-02-17', 'Chinese New Year'),
    ('2026-02-18', 'Chinese New Year'),
    ('2026-03-21', 'Hari Raya Puasa'),
    ('2026-04-03', 'Good Friday'),
    ('2026-05-01', 'Labour Day'),
    ('2026-05-27', 'Hari Raya Haji'),
    ('2026-05-31', 'Vesak Day'),
    ('2026-06-01', 'Vesak Day (observed)'),
    ('2026-08-09', 'National Day'),
    ('2026-08-10', 'National Day (observed)'),
    ('2026-11-08', 'Deepavali'),
    ('2026-11-09', 'Deepavali (observed)'),
    ('2026-12-25', 'Christmas Day'),
    ('2027-01-01', 'New Year''s Day'),
    ('2027-02-06', 'Chinese New Year'),
    ('2027-02-07', 'Chinese New Year'),
    ('2027-02-08', 'Chinese New Year (observed)'),
    ('2027-03-10', 'Hari Raya Puasa'),
    ('2027-03-26', 'Good Friday'),
    ('2027-05-01', 'Labour Day'),
    ('2027-05-17', 'Hari Raya Haji'),
    ('2027-05-20', 'Vesak Day'),
    ('2027-08-09', 'National Day'),
    ('2027-10-28', 'Deepavali'),
    ('2027-12-25', 'Christmas Day')
ON CONFLICT DO NOTHING;

-- ---- Arrival history, packed by pack_arrivals.py from the poller's local store ----

-- Each call of a service at a stop. Most stops have one per service. An interchange often
-- has two: a direction that starts there and one that ends there. Some stops are served in
-- both directions, and a loop can pass the same stop twice in one direction (visit_number,
-- as LTA counts them). Buses on a call that `ends_here` can't be boarded. Where one
-- `starts_here`, LTA has no GPS for it yet, only when it's scheduled to leave.
CREATE OR REPLACE VIEW stop_passes AS
SELECT r.bus_stop_code, r.service_no, r.direction,
       (row_number() OVER (PARTITION BY r.bus_stop_code, r.service_no, r.direction
                           ORDER BY r.stop_sequence))::smallint AS visit_number,
       r.stop_sequence,
       terminus.bus_stop_code AS destination_code,
       r.stop_sequence = terminus.stop_sequence AS ends_here,
       r.wd_first_bus, r.wd_last_bus, r.sat_first_bus, r.sat_last_bus, r.sun_first_bus, r.sun_last_bus,
       r.stop_sequence = 1 AS starts_here
FROM bus_routes r,
     LATERAL (SELECT t.bus_stop_code, t.stop_sequence FROM bus_routes t
              WHERE t.service_no = r.service_no AND t.direction = r.direction
              ORDER BY t.stop_sequence DESC LIMIT 1) terminus;

-- Which direction of p_service a bus at p_stop is running, from the destination LTA gives
-- for it. A short trip that ends early is matched to the direction that goes on to there.
-- Some destinations aren't on the listed route at all; then it's the only direction that can
-- be boarded here, as LTA doesn't list buses that finish at the stop. NULL if that doesn't
-- settle it, as at the terminus of two loops that share it.
CREATE OR REPLACE FUNCTION direction_of(p_stop text, p_service text, p_destination text)
RETURNS smallint LANGUAGE sql STABLE AS $$
    WITH candidates AS (
        SELECT p.direction, p.ends_here,
               CASE WHEN p.destination_code = p_destination THEN 1
                    WHEN EXISTS (SELECT 1 FROM bus_routes r
                                 WHERE r.service_no = p_service AND r.direction = p.direction
                                   AND r.stop_sequence > p.stop_sequence AND r.bus_stop_code = p_destination) THEN 2
               END AS match  -- NULL: this direction doesn't go there
        FROM stop_passes p
        WHERE p.bus_stop_code = p_stop AND p.service_no = p_service
    )
    SELECT CASE WHEN count(DISTINCT direction) = 1 THEN min(direction) END
    FROM candidates
    WHERE (SELECT count(DISTINCT direction) FROM candidates) = 1  -- only one it can be
       OR match = (SELECT min(match) FROM candidates)
       OR (NOT ends_here AND NOT EXISTS (SELECT 1 FROM candidates WHERE match IS NOT NULL))
$$;

-- Each service's first and last bus at each stop by day type, in minutes after midnight of
-- the service day. A last bus earlier than the first is after midnight: 00:20 is 1460. When
-- both are before 03:00 the whole trip is late at night (LTA lists several hundred, e.g.
-- 00:15-00:30) and belongs to the evening before: 1455-1470.
CREATE OR REPLACE VIEW service_times AS
WITH times AS (
    SELECT bus_stop_code, service_no, day_type,
           extract(epoch FROM f)::int / 60 + CASE WHEN greatest(f, l) < '03:00' THEN 1440 ELSE 0 END AS first_min,
           extract(epoch FROM l)::int / 60 AS last_min,
           direction, visit_number, destination_code, ends_here, starts_here
    FROM stop_passes,
         LATERAL (VALUES ('wd', wd_first_bus, wd_last_bus),
                         ('sat', sat_first_bus, sat_last_bus),
                         ('sun', sun_first_bus, sun_last_bus)) v(day_type, f, l)
    WHERE f IS NOT NULL AND l IS NOT NULL
)
SELECT bus_stop_code, service_no, day_type, first_min,
       last_min + CASE WHEN last_min < first_min THEN 1440 ELSE 0 END AS last_min,
       direction, visit_number, destination_code, ends_here, starts_here
FROM times;

-- When a service day ends at a stop: halfway through the overnight gap between its last
-- bus and the next first bus, in minutes after midnight. A normal service (last 00:20,
-- first 05:30) cuts at 02:55. One that's finished long before midnight, like a morning
-- peak service, would cut the evening before, so it cuts at midnight. A night service
-- (first 23:30, last 04:30) would cut at 14:00, but is capped at 12:00 so a service day's
-- arrivals always fit daily_arrivals' offsets.
-- Arrivals before the cutoff belong to the previous day's service.
CREATE OR REPLACE VIEW service_day_cutoffs AS
SELECT bus_stop_code, service_no,
       least(greatest((max(last_min) + min(first_min) - 1440) / 2, 0), 720) AS cutoff_min
FROM service_times
GROUP BY 1, 2;

-- One row per stop, service, visit, destination and service day: about 3 bytes per arrival.
CREATE TABLE IF NOT EXISTS daily_arrivals (
    bus_stop_code   text,
    service_no      text,
    visit_number    smallint,  -- 2 = second pass of a loop service
    service_date    date,
    -- As LTA gave it; direction_of() makes a direction of it. '' if unknown
    destination_code text NOT NULL DEFAULT '',
    -- Estimated arrival times in 4-second units after midnight (SG) of service_date, in
    -- order. smallint holds up to 36.4 hours: a 00:20 last bus is 21900 (87600 s / 4).
    arrival_offsets smallint[] NOT NULL,
    -- Buses listed without live GPS, in the same units. One was due, but the time is only
    -- the timetable's. NULL if there were none.
    unmonitored_offsets smallint[],
    PRIMARY KEY (bus_stop_code, service_no, visit_number, service_date, destination_code)
);
-- Bring a table made by an earlier version up to date
ALTER TABLE daily_arrivals ADD COLUMN IF NOT EXISTS unmonitored_offsets smallint[];
ALTER TABLE daily_arrivals ADD COLUMN IF NOT EXISTS destination_code text NOT NULL DEFAULT '';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
        WHERE i.indrelid = 'daily_arrivals'::regclass AND i.indisprimary AND a.attname = 'destination_code'
    ) THEN
        ALTER TABLE daily_arrivals DROP CONSTRAINT daily_arrivals_pkey;
        ALTER TABLE daily_arrivals
            ADD PRIMARY KEY (bus_stop_code, service_no, visit_number, service_date, destination_code);
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS packed_days (
    service_date date PRIMARY KEY,
    packed_at    timestamptz NOT NULL DEFAULT now(),
    rows_packed  int NOT NULL,
    arrivals     int NOT NULL
);

-- Periods the poller was running with no gap over 5 minutes (the tracker's MAX_GAP) and no
-- API outage, up to the end of the last packed day. Lets analysis tell "no bus came" from
-- "we weren't watching". Allow 5 minutes after the start of a period: arrivals are only
-- recorded from each stop's second poll.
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

-- Every packed arrival of p_service at p_stop in [p_from, p_to). `monitored` is false for
-- buses listed without live GPS, whose time is only the timetable's. direction and
-- visit_number say which of stop_passes it is; direction is NULL if we can't tell. History
-- lags real time by a couple of days: recent days are on the poller's machine until they're
-- packed.
DROP FUNCTION IF EXISTS stop_history(text, text, timestamptz, timestamptz);  -- to allow new result columns
CREATE FUNCTION stop_history(p_stop text, p_service text, p_from timestamptz, p_to timestamptz)
RETURNS TABLE (
    arrived_at timestamptz, visit_number smallint, monitored boolean, direction smallint, destination_code text
) LANGUAGE sql STABLE AS $$
    WITH packed AS (
        SELECT * FROM daily_arrivals d
        WHERE d.bus_stop_code = p_stop
          AND d.service_no = p_service
          AND d.service_date BETWEEN (p_from AT TIME ZONE 'Asia/Singapore')::date - 1
                                 AND (p_to AT TIME ZONE 'Asia/Singapore')::date
    ),
    directions AS MATERIALIZED (
        SELECT x.destination_code, direction_of(p_stop, p_service, x.destination_code) AS direction
        FROM (SELECT DISTINCT p.destination_code FROM packed p) x
    ),
    calls AS MATERIALIZED (
        SELECT s.direction, max(s.visit_number) AS visits
        FROM stop_passes s WHERE s.bus_stop_code = p_stop AND s.service_no = p_service
        GROUP BY 1
    )
    SELECT a.arrived_at, a.visit_number, a.monitored, a.direction, a.destination_code
    FROM (
        SELECT (p.service_date::timestamp + make_interval(secs => 4 * o)) AT TIME ZONE 'Asia/Singapore' AS arrived_at,
               least(p.visit_number, c.visits) AS visit_number,
               v.monitored,
               d.direction,
               p.destination_code
        FROM packed p
        JOIN directions d USING (destination_code)
        LEFT JOIN calls c ON c.direction = d.direction,
             LATERAL (VALUES (p.arrival_offsets, true), (p.unmonitored_offsets, false)) v(offsets, monitored),
             unnest(v.offsets) o
    ) a
    WHERE a.arrived_at >= p_from AND a.arrived_at < p_to
$$;

-- If you reach p_stop at p_at (Singapore time) on a p_day_type day ('wd', 'sat' or 'sun';
-- public holidays count as 'sun'), how long do you wait for p_service?
--   SELECT * FROM typical_wait('11361', '92', '08:00', 'wd');
--
-- Buses that end at p_stop don't count. Where p_service leaves p_stop in both directions
-- it's the first bus either way, unless you give p_direction (see stop_passes).
--
-- Days are service days: after midnight you're still on the evening before's service, so
-- 00:15 with 'sat' is the night of Saturday to Sunday.
--
-- Looks back p_days days from p_as_of. `days` is how many the percentiles are based on; at 0
-- they're NULL, because there's nothing to go on: no history yet, or the timetable has no
-- p_service at p_stop between p_at and p_horizon later. A day when no bus came within
-- p_horizon is in days_no_bus, and is a p_horizon wait in the percentiles. Left out:
--   * days the poller didn't fully cover, or that aren't packed yet
--   * days_no_gps: a bus without live GPS was due before the first tracked one, or one whose
--     direction isn't known came before it, so we can't say how long the wait was
-- Where p_service starts at p_stop there's no GPS, but buses leave when they're scheduled
-- to, give or take a minute or two, so there the scheduled times count.
DROP FUNCTION IF EXISTS typical_wait(text, text, time, text, int, interval);
DROP FUNCTION IF EXISTS typical_wait(text, text, time, text, int, interval, timestamptz);
DROP FUNCTION IF EXISTS typical_wait(text, text, time, text, int, interval, timestamptz, int);
CREATE FUNCTION typical_wait(
    p_stop     text,
    p_service  text,
    p_at       time,
    p_day_type text,
    p_days     int         DEFAULT 28,
    p_horizon  interval    DEFAULT '60 minutes',
    p_as_of    timestamptz DEFAULT now(),
    p_direction int        DEFAULT NULL
)
RETURNS TABLE (days int, days_no_bus int, median_wait_min numeric, p90_wait_min numeric, days_no_gps int)
LANGUAGE sql STABLE AS $$
    WITH passes AS MATERIALIZED (
        SELECT s.direction, s.visit_number, s.day_type, s.first_min, s.last_min, s.starts_here
        FROM service_times s
        WHERE s.bus_stop_code = p_stop AND s.service_no = p_service AND NOT s.ends_here
          AND s.direction = coalesce(p_direction, s.direction)
    ),
    at_time AS (
        -- p_at as time since midnight of the service day; no row if p_service doesn't stop here
        SELECT p_at - time '00:00'
               + CASE WHEN p_at < time '00:00' + make_interval(mins => c.cutoff_min)
                      THEN interval '24 hours' ELSE interval '0' END AS since_midnight
        FROM service_day_cutoffs c
        WHERE c.bus_stop_code = p_stop AND c.service_no = p_service
    ),
    dates AS (
        SELECT (d + a.since_midnight) AT TIME ZONE 'Asia/Singapore' AS t0
        FROM at_time a,
             generate_series(1, p_days) AS ago,
             LATERAL (SELECT (p_as_of AT TIME ZONE 'Asia/Singapore')::date - ago AS d) service_day
        WHERE CASE
                  WHEN EXISTS (SELECT 1 FROM public_holidays h WHERE h.holiday = d) THEN 'sun'
                  WHEN extract(isodow FROM d) = 6 THEN 'sat'
                  WHEN extract(isodow FROM d) = 7 THEN 'sun'
                  ELSE 'wd'
              END = p_day_type
          AND EXISTS (
                  SELECT 1 FROM passes s
                  WHERE s.day_type = p_day_type
                    AND a.since_midnight <= make_interval(mins => s.last_min)
                    AND a.since_midnight + p_horizon >= make_interval(mins => s.first_min)
              )
    ),
    history AS MATERIALIZED (
        SELECT h.arrived_at,
               h.direction IS NOT NULL AND (
                   h.monitored OR EXISTS (SELECT 1 FROM passes s WHERE s.starts_here AND s.direction = h.direction
                                                                   AND s.visit_number = h.visit_number)
               ) AS tracked
        FROM stop_history(p_stop, p_service,
                          (SELECT min(t0) FROM dates), (SELECT max(t0) FROM dates) + p_horizon) h
        WHERE h.direction IS NULL
           OR EXISTS (SELECT 1 FROM passes s WHERE s.direction = h.direction AND s.visit_number = h.visit_number)
    ),
    firsts AS (
        SELECT c.t0,
               min(h.arrived_at) FILTER (WHERE h.tracked) AS tracked,
               min(h.arrived_at) FILTER (WHERE NOT h.tracked) AS untracked
        FROM dates c
        LEFT JOIN history h ON h.arrived_at >= c.t0 AND h.arrived_at < c.t0 + p_horizon
        WHERE poller_covered(p_stop, c.t0 - interval '5 minutes', c.t0 + p_horizon)
        GROUP BY c.t0
    ),
    waits AS (
        SELECT tracked IS NULL AS no_bus,
               coalesce(untracked < coalesce(tracked, 'infinity'), false) AS no_gps,
               extract(epoch FROM coalesce(tracked - t0, p_horizon)) / 60 AS wait
        FROM firsts
    )
    SELECT count(*) FILTER (WHERE NOT no_gps)::int,
           count(*) FILTER (WHERE no_bus AND NOT no_gps)::int,
           round((percentile_cont(0.5) WITHIN GROUP (ORDER BY wait) FILTER (WHERE NOT no_gps))::numeric, 1),
           round((percentile_cont(0.9) WITHIN GROUP (ORDER BY wait) FILTER (WHERE NOT no_gps))::numeric, 1),
           count(*) FILTER (WHERE no_gps)::int
    FROM waits
$$;
