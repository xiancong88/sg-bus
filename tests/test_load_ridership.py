import io
import zipfile
from datetime import date

import pytest

from load_ridership import day_counts, previous_month, read_volume, to_rows

CSV = (
    "YEAR_MONTH,DAY_TYPE,TIME_PER_HOUR,PT_TYPE,PT_CODE,TOTAL_TAP_IN_VOLUME,TOTAL_TAP_OUT_VOLUME\n"
    "2026-09,WEEKDAY,8,BUS,11361,440,20\n"
    "2026-09,WEEKENDS/HOLIDAY,8,BUS,11361,80,10\n"
    "2026-09,WEEKDAY,,BUS,11361,0,2\n"
)


@pytest.mark.parametrize("today, expected", [(date(2026, 10, 26), "202609"), (date(2026, 1, 5), "202512")])
def test_previous_month(today, expected):
    assert previous_month(today) == expected


def test_day_counts_moves_weekday_holidays_to_weekends():
    assert day_counts("2026-09", set()) == {"WEEKDAY": 22, "WEEKENDS/HOLIDAY": 8}
    assert day_counts("2026-09", {date(2026, 9, 1)}) == {"WEEKDAY": 21, "WEEKENDS/HOLIDAY": 9}


def test_read_volume_accepts_zip_or_csv():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("transport_node_bus_202609.csv", CSV)
    assert read_volume(buf.getvalue()) == read_volume(CSV.encode())


def test_to_rows_skips_rows_without_hour():
    year_month, rows = to_rows(read_volume(CSV.encode()), set())
    assert year_month == "2026-09"
    assert sorted(rows) == [
        ("WEEKDAY", 8, "11361", "2026-09", 440, 20, 22),
        ("WEEKENDS/HOLIDAY", 8, "11361", "2026-09", 80, 10, 8),
    ]
