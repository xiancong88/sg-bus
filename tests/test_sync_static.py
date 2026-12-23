from datetime import time

import pytest

from sync_static import DATASETS, _hhmm, dedupe, key_indexes


@pytest.mark.parametrize(
    "value, expected",
    [("0530", time(5, 30)), ("0030", time(0, 30)), ("2400", time(0, 0)), ("-", None), ("", None), (None, None)],
)
def test_hhmm(value, expected):
    assert _hhmm(value) == expected


def test_dedupe_keeps_last_row_per_key():
    rows = [("7", 1, 1, "a"), ("7", 1, 2, "b"), ("7", 1, 1, "c")]
    assert sorted(dedupe(rows, [0, 1, 2])) == [("7", 1, 1, "c"), ("7", 1, 2, "b")]


def test_key_indexes_rejects_unknown_column():
    with pytest.raises(ValueError):
        key_indexes("t", ["a", "b"], ["a", "nope"])


@pytest.mark.parametrize("table, columns, pk, _fetch, _to_rows", DATASETS, ids=[d[0] for d in DATASETS])
def test_datasets_primary_keys_are_columns(table, columns, pk, _fetch, _to_rows):
    key_indexes(table, columns, pk)
