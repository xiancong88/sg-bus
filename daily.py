"""The daily job: everything that touches Neon, in one session.

Usage:
    DATABASE_URL=... LTA_API_KEY=... python daily.py

1. Fetch stops, services and routes from LTA (before connecting, so Neon isn't kept
   awake while we wait on the API) and swap them into Neon.
2. Load last month's ridership into Neon, if it's new.
3. Refresh the poller's local caches (timetable, ridership) from Neon.
4. Pack finished days from the local store into Neon, and prune old local detail.

Neon's free-tier compute then wakes once a day for a few minutes. Run it on the
poller's machine (it needs the local store), e.g. daily at 04:30 Singapore time, after
the night's last buses. A failed step doesn't stop the others; the job exits non-zero
if any failed, so the scheduler records it.
"""
from __future__ import annotations

import logging
import os
import sys
import traceback
from pathlib import Path

import psycopg

import load_ridership
import local_store
import pack_arrivals
import sync_static
from lta import LTADataMall

SCHEMA = Path(__file__).with_name("schema.sql")


def main() -> None:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("Set DATABASE_URL to your Neon connection string")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = LTADataMall()
    local = local_store.connect()
    failed = []

    def step(name, fn, *args, **kwargs):
        print(f"== {name}")
        try:
            return fn(*args, **kwargs)
        except Exception:
            traceback.print_exc()
            failed.append(name)

    fetched = step("Fetch static data from LTA", sync_static.fetch_all, client)
    with psycopg.connect(database_url, autocommit=True) as neon:
        neon.execute(SCHEMA.read_text())
        if fetched:
            step("Write static data", sync_static.write_all, neon, fetched)
        step("Ridership", load_ridership.load, neon, client=client)
        counts = step("Refresh local caches", local_store.refresh_caches, local, neon)
        if counts:
            print(f"  {counts[0]:,} route stops, {counts[1]:,} ridership rows")
        step("Pack arrivals", pack_arrivals.pack, neon, local)

    if failed:
        sys.exit(f"Failed: {', '.join(failed)}")
    print("Done")


if __name__ == "__main__":
    main()
