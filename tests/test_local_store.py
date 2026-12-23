import local_store
from poller import SG, Ridership, active_stops, load_windows
from datetime import datetime


def test_caches_feed_the_poller(tmp_path):
    local = local_store.connect(tmp_path / "poller.sqlite3")
    # Stop S: a 05:30-23:30 service plus a late short trip 00:03-00:52, weekdays only
    local_store.replace_caches(
        local,
        [("S", 330, 1410, None, None, None, None), ("S", 3, 52, None, None, None, None)],
        [("WEEKDAY", 8, "S", 120.0)],
    )
    windows = load_windows(local)
    assert windows["wd"]["S"] == [(-27, 82), (300, 1440)]
    assert active_stops(windows, datetime(2026, 10, 27, 3, 30, tzinfo=SG)) == []
    assert Ridership.load(local).tap_ins == {("WEEKDAY", 8, "S"): 120.0}


def test_windows_when_stops_should_list_buses(tmp_path):
    local = local_store.connect(tmp_path / "poller.sqlite3")
    local_store.replace_caches(
        local,
        [
            ("S", 330, 20, None, None, None, None),  # last bus 00:20
            ("S", 15, 30, None, None, None, None),  # a late trip as long as the margin
            ("T", 400, 410, None, None, None, None),  # too short to tell
        ],
        [],
    )
    windows = load_windows(local, before=0, after=-15)
    assert windows["wd"] == {"S": [(15, 15), (330, 1445)]}


def test_empty_refresh_keeps_existing_cache(tmp_path):
    local = local_store.connect(tmp_path / "poller.sqlite3")
    local_store.replace_caches(local, [("S", 330, 1410, None, None, None, None)], [("WEEKDAY", 8, "S", 1.0)])
    local_store.replace_caches(local, [], [])
    assert local.execute("SELECT count(*) FROM route_times").fetchone()[0] == 1
    assert local.execute("SELECT count(*) FROM ridership").fetchone()[0] == 1


def test_prune(tmp_path):
    local = local_store.connect(tmp_path / "poller.sqlite3")
    local.executemany("INSERT INTO arrival_events VALUES ('S', '7', 'X', 1, ?, ?, ?, 1)", [(t, t, t) for t in (100, 200)])
    local.executemany("INSERT INTO poller_cycles VALUES (?, 10, 0, NULL)", [(100,), (200,)])
    local.executemany("INSERT INTO arrival_snapshots (polled_at, bus_stop_code, service_no) VALUES (?, 'S', '7')", [(100,), (200,)])
    assert local_store.prune(local, detail_before=150, snapshots_before=250) == (1, 1, 2)
