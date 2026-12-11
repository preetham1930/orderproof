"""Shared fixtures.

Database tests use the URL in ORDERPROOF_DB_URL (default: the docker-compose Postgres on port 55432).
Each test gets an empty `public` schema with all migrations applied, so tests never see each
other's rows. Tests that need Postgres are skipped, not failed, when it isn't reachable.
"""

import os

import psycopg
import pytest

DEFAULT_URL = "postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof"


def pytest_configure(config):
    """Guard-break hook, used only by scripts/break_guards.py.

    ORDERPROOF_BREAK=<guard name> replaces that guard with one that always says yes.
    ORDERPROOF_BREAK=fail_open makes a guard that raises count as a yes.
    The production code has no such switch; the break exists only inside this test process.
    """
    target = os.environ.get("ORDERPROOF_BREAK")
    if not target:
        return
    from orderproof import guards
    from orderproof.models import Decision

    if target == "fail_open":
        guards._error_decision = lambda name, exc: Decision(name, True, "BROKEN: exception ignored")
        return
    names = [n for n, _ in guards.REGISTRY]
    if target not in names:
        raise pytest.UsageError(f"ORDERPROOF_BREAK={target!r} is not a guard: {names}")

    def always_yes(*_args, _n=target):
        return Decision(_n, True, "BROKEN: always yes")

    guards.REGISTRY[names.index(target)] = (target, always_yes)
    setattr(guards, target, always_yes)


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


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_broker_sim(port: int):
    """Start the broker SIMULATOR as its own OS process, so it outlives any worker we kill."""
    import subprocess
    import sys
    import time

    import httpx

    proc = subprocess.Popen([sys.executable, "-m", "orderproof.broker_sim", "--port", str(port)])
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/sim/health", timeout=0.5).status_code == 200:
                return proc, url
        except httpx.HTTPError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("broker simulator did not start")


@pytest.fixture(scope="session")
def _broker_proc():
    proc, url = start_broker_sim(free_port())
    yield url
    proc.kill()
    proc.wait()


@pytest.fixture
def broker(_broker_proc):
    """URL of a running broker simulator, reset to a clean state for this test."""
    import httpx

    httpx.post(f"{_broker_proc}/sim/reset").raise_for_status()
    return _broker_proc


@pytest.fixture
def conn(dburl):
    with psycopg.connect(dburl, autocommit=True) as c:
        yield c
