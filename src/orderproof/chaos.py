"""Chaos harness (a testing tool, not part of the order path).

Starts the broker SIMULATOR and several worker processes, queues N orders, hard-kills random workers while
they are sending (TerminateProcess on Windows, SIGKILL on Linux: no cleanup code runs), restarts them, and
then checks the only thing that matters: one broker order per intent, no intent lost.

    python -m orderproof.chaos --scenario kill --orders 500
    python -m orderproof.chaos --scenario timeouts
    python -m orderproof.chaos --scenario storm
    python -m orderproof.chaos --scenario throughput --orders 2000

Writes results/chaos_<scenario>.json. Uses its own database (orderproof_chaos) and wipes it each run.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import statistics
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psycopg

from . import gate
from .db import migrate

SCENARIOS = {
    # Every accepted order is held 150 ms before the broker answers, so most kills land after the broker
    # has the order and before the worker has recorded it: the case that duplicates or loses orders.
    "kill": {"faults": {"dedupe": False, "latency_ms": 20, "hold_after_accept_s": 0.15}, "kills": 40},
    # The first 60 accepted orders are answered only after the client has given up (timeout 1 s).
    "timeouts": {"faults": {"dedupe": False, "hold_after_accept_s": 1.5, "hold_after_accept_count": 60},
                 "kills": 0},
    # The broker allows 40 requests per second across all workers; the rest get 429 + Retry-After.
    "storm": {"faults": {"dedupe": False, "rate_limit_per_s": 40}, "kills": 0},
    # No faults: how fast is the path on this machine?
    "throughput": {"faults": {"dedupe": False}, "kills": 0},
    # Negative control: workers whose claim query has FOR UPDATE SKIP LOCKED removed. This run is EXPECTED
    # to fail; it shows the harness can see duplicates when the locking is wrong.
    "broken_claim": {"faults": {"dedupe": False}, "kills": 0, "break_claim": True},
}

# Patches the claim query inside the worker process only; orderproof/worker.py itself has no such switch.
_BROKEN_WORKER = (
    "import sys, orderproof.worker as w; "
    "w.CLAIM_SQL = w.CLAIM_SQL.replace('FOR UPDATE SKIP LOCKED', ''); "
    "sys.argv = ['worker'] + sys.argv[1:]; w.main()"
)


def _admin_url(url: str) -> str:
    return url.rsplit("/", 1)[0] + "/postgres"


def fresh_db(base_url: str, name: str = "orderproof_chaos") -> str:
    with psycopg.connect(_admin_url(base_url), autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            c.execute(f'CREATE DATABASE "{name}"')
    url = base_url.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS public CASCADE")
        c.execute("CREATE SCHEMA public")
    migrate(url)
    return url


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_sim() -> tuple[subprocess.Popen, str]:
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "orderproof.broker_sim", "--port", str(port)])
    url = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            if httpx.get(f"{url}/sim/health", timeout=0.5).status_code == 200:
                return proc, url
        except httpx.HTTPError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("simulator did not start")


def _start_worker(db: str, broker: str, wid: str, lease: float, timeout: float,
                  broken: bool = False) -> subprocess.Popen:
    entry = ["-c", _BROKEN_WORKER] if broken else ["-m", "orderproof.worker"]
    return subprocess.Popen(
        [sys.executable, *entry, "--db", db, "--broker", broker, "--id", wid,
         "--lease", str(lease), "--timeout", str(timeout)],
        stdout=subprocess.DEVNULL,
    )


def _queue(db: str, n: int) -> None:
    from dataclasses import replace
    from datetime import timedelta
    from decimal import Decimal as D
    from zoneinfo import ZoneInfo

    from .models import AccountState, MarketContext, OrderIntent, Policy, Quote

    # A fixed time in the regular session, so the run does not depend on when it is started
    # (overnight, an order would correctly be queued for the next open and the run would wait for it).
    now = datetime(2026, 12, 10, 15, 0, tzinfo=ZoneInfo("America/New_York"))
    p = Policy(D("1000"), D("500"), D("0"), frozenset({"AAPL"}), frozenset({"equity"}), D("1"), D("1"), 0, 0,
               False, False, 3600)
    a = AccountState("acct-1", D("1000000"), D("1000000"))
    c = MarketContext(now=now, earnings_dates={"AAPL": ()},
                      quotes={"AAPL": Quote("AAPL", D("199.99"), D("200.01"), now - timedelta(seconds=1))})
    base = OrderIntent("x", "acct-1", "AAPL", "equity", "buy", D("1"), "limit", now - timedelta(seconds=1),
                       "Technology", D("200.00"))
    with psycopg.connect(db, autocommit=True) as conn:
        for k in range(n):
            assert gate.submit_intent(conn, replace(base, intent_id=f"chaos-{k:05d}"), a, p, c).allowed


def run(scenario: str, base_db: str, n_orders: int, n_workers: int = 4, lease: float = 3.0, timeout: float = 1.0,
        seed: int = 7, max_seconds: float = 300, kills: int | None = None) -> dict:
    cfg = dict(SCENARIOS[scenario])
    if kills is not None:
        cfg["kills"] = kills
    rng = random.Random(seed)
    db = fresh_db(base_db)
    sim, broker = _start_sim()
    workers: dict[str, subprocess.Popen] = {}
    kills = []
    try:
        httpx.post(f"{broker}/sim/faults", json=cfg["faults"]).raise_for_status()
        _queue(db, n_orders)
        t0 = time.monotonic()
        # Each restart gets a new id (w2g0, w2g1, ...), so rows abandoned by one incarnation are never
        # counted again when a later incarnation of the same slot is killed.
        gen = {f"w{k}": 0 for k in range(n_workers)}
        for slot in gen:
            workers[slot] = _start_worker(db, broker, f"{slot}g0", lease, timeout, cfg.get("break_claim", False))
        with psycopg.connect(db, autocommit=True) as conn:
            while time.monotonic() - t0 < max_seconds:
                left = conn.execute(
                    "SELECT count(*) FROM outbox WHERE state NOT IN ('acked', 'rejected')").fetchone()[0]
                if left == 0:
                    break
                if len(kills) < cfg["kills"]:
                    time.sleep(rng.uniform(0.2, 0.6))
                    slot = rng.choice(sorted(workers))
                    wid = f"{slot}g{gen[slot]}"
                    workers[slot].kill()  # hard kill: TerminateProcess / SIGKILL
                    workers[slot].wait()
                    abandoned = conn.execute(
                        "SELECT count(*) FROM outbox WHERE state = 'sending' AND lease_owner LIKE %s", (f"{wid}:%",)
                    ).fetchone()[0]
                    kills.append({"worker": wid, "rows_abandoned_mid_send": abandoned})
                    gen[slot] += 1
                    workers[slot] = _start_worker(db, broker, f"{slot}g{gen[slot]}", lease, timeout,
                                                  cfg.get("break_claim", False))
                else:
                    time.sleep(0.05)
            elapsed = time.monotonic() - t0
            states = dict(conn.execute("SELECT state, count(*) FROM outbox GROUP BY state").fetchall())
            ev = dict(conn.execute("SELECT event, count(*) FROM order_events GROUP BY event").fetchall())
            lat = [float(r[0]) for r in conn.execute(
                """SELECT extract(epoch FROM (a.at - c.at)) * 1000 FROM order_events a
                   JOIN LATERAL (SELECT at FROM order_events c WHERE c.intent_id = a.intent_id
                                 AND c.event = 'claimed' ORDER BY id DESC LIMIT 1) c ON true
                   WHERE a.event = 'acked'""")]
        stats = httpx.get(f"{broker}/sim/stats").json()
    finally:
        for p in workers.values():
            p.kill()
        sim.kill()

    lat.sort()
    result = {
        "scenario": scenario,
        "when_utc": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
        "machine": f"{platform.system()} {platform.release()}, {platform.processor() or platform.machine()}",
        "python": platform.python_version(),
        "orders_queued": n_orders,
        "worker_processes": n_workers,
        "lease_s": lease,
        "http_timeout_s": timeout,
        "faults": cfg["faults"],
        "hard_kills": len(kills),
        "kills_that_abandoned_a_send": sum(1 for k in kills if k["rows_abandoned_mid_send"]),
        "rows_abandoned_mid_send": sum(k["rows_abandoned_mid_send"] for k in kills),
        "outbox_states": states,
        "broker_orders_accepted": stats["accepted"],
        "broker_post_requests": stats["post_requests"],
        "broker_429s": stats["rate_limited"],
        "intents_with_more_than_one_broker_order": stats["client_ids_with_more_than_one_order"],
        "intents_with_no_broker_order": n_orders - stats["distinct_client_order_ids"],
        "broker_orders_beyond_one_per_intent": stats["accepted"] - stats["distinct_client_order_ids"],
        "events": {k: ev.get(k, 0) for k in ("reconciled_found", "reconciled_not_found", "reconcile_unknown",
                                              "rate_limited", "stale_write_ignored")},
        "elapsed_s": round(elapsed, 2),
        "orders_per_s": round(n_orders / elapsed, 1),
        "last_claim_to_ack_ms": {
            "p50": round(statistics.median(lat), 1) if lat else None,
            "p99": round(lat[min(len(lat) - 1, int(len(lat) * 0.99))], 1) if lat else None,
            "n": len(lat),
        },
    }
    result["passed"] = (
        states == {"acked": n_orders}
        and result["intents_with_more_than_one_broker_order"] == 0
        and result["intents_with_no_broker_order"] == 0
        and stats["accepted"] == n_orders
    )
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    ap.add_argument("--orders", type=int, default=500)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--db", default="postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    r = run(a.scenario, a.db, a.orders, a.workers, seed=a.seed)
    out = Path("results") / f"chaos_{a.scenario}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(r, indent=2) + "\n")
    print(json.dumps(r, indent=2))
    raise SystemExit(0 if r["passed"] else 1)


if __name__ == "__main__":
    main()
