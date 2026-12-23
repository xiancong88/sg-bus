import os
import uuid
from pathlib import Path

import pytest

SCHEMA = Path(__file__).parent.parent / "schema.sql"


@pytest.fixture
def neon():
    """A connection to a real Postgres with schema.sql applied, in a throwaway schema.

    Set TEST_DATABASE_URL to run these (see README). DATABASE_URL is deliberately ignored,
    so the tests can't end up in the real history.
    """
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set: the SQL is NOT being tested")
    import psycopg

    name = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {name}")
        try:
            conn.execute(f"SET search_path = {name}")
            conn.execute(SCHEMA.read_text())
            yield conn
        finally:
            conn.execute(f"DROP SCHEMA {name} CASCADE")
