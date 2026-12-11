"""Shared fixtures.

Database tests use the URL in ORDERPROOF_DB_URL (default: the docker-compose Postgres on port 55432).
Each test gets an empty `public` schema with all migrations applied, so tests never see each
other's rows. Tests that need Postgres are skipped, not failed, when it isn't reachable.
"""

import os

import psycopg
import pytest

DEFAULT_URL = "postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof"


def db_url() -> str:
    return os.environ.get("ORDERPROOF_DB_URL", DEFAULT_URL)


@pytest.fixture
def dburl():
    url = db_url()
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as e:  # pragma: no cover - depends on the machine
        pytest.skip(f"PostgreSQL not reachable at {url}: {e}")
    with conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
    from orderproof.db import migrate

    migrate(url)
    return url


@pytest.fixture
def conn(dburl):
    with psycopg.connect(dburl, autocommit=True) as c:
        yield c
