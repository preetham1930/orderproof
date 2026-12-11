"""Real worker processes racing for the same outbox in PostgreSQL. No threads, no shared memory."""

import subprocess
import sys
from decimal import Decimal as D

import httpx
import pytest

from orderproof import gate
from tests.factories import account, ctx, intent, policy

pytestmark = [pytest.mark.db, pytest.mark.slow]

N_ORDERS = 300
N_WORKERS = 4


def test_four_worker_processes_send_each_order_exactly_once(conn, dburl, broker):
    httpx.post(f"{broker}/sim/faults", json={"dedupe": False}).raise_for_status()  # no broker safety net
    # In-flight orders count against the limits, so 300 x $400 needs a big account and loose limits.
    big = account(equity=D("10000000"), start_of_day_equity=D("10000000"))
    loose = policy(max_position_pct=D("1"), max_sector_pct=D("1"))
    for n in range(N_ORDERS):
        assert gate.submit_intent(conn, intent(intent_id=f"i-{n}"), big, loose, ctx()).allowed

    procs = [
        subprocess.Popen([sys.executable, "-m", "orderproof.worker", "--db", dburl, "--broker", broker,
                          "--id", f"w{k}", "--idle-exit", "1.5"], stdout=subprocess.PIPE, text=True)
        for k in range(N_WORKERS)
    ]
    outs = [p.communicate(timeout=120)[0] for p in procs]
    assert all(p.returncode == 0 for p in procs), outs

    states = dict(conn.execute("SELECT state, count(*) FROM outbox GROUP BY state").fetchall())
    assert states == {"acked": N_ORDERS}

    s = httpx.get(f"{broker}/sim/stats").json()
    assert s["accepted"] == N_ORDERS
    assert s["distinct_client_order_ids"] == N_ORDERS
    assert s["client_ids_with_more_than_one_order"] == 0
    assert s["post_requests"] == N_ORDERS  # not one wasted or repeated send

    per_worker = dict(conn.execute(
        "SELECT actor, count(*) FROM order_events WHERE event = 'acked' GROUP BY actor").fetchall())
    assert len(per_worker) >= 2, f"work was not shared: {per_worker}"
    assert sum(per_worker.values()) == N_ORDERS
