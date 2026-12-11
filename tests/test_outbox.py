"""The outbox: an allowed order is sent exactly once, and a doubtful send is reconciled, never resent blindly.

These tests drive one worker step at a time in this process. tests/test_workers_multiprocess.py runs real
worker processes; tests/test_chaos.py (M4) kills them.
"""

from dataclasses import replace
from decimal import Decimal as D

import httpx
import pytest

from orderproof import gate, worker
from orderproof.broker_client import BrokerClient
from tests.factories import account, ctx, intent, policy

pytestmark = pytest.mark.db


def faults(url, **kw):
    httpx.post(f"{url}/sim/faults", json=kw).raise_for_status()


def sim_stats(url):
    return httpx.get(f"{url}/sim/stats").json()


def row(conn, intent_id="i-1"):
    r = conn.execute(
        "SELECT state, attempts, broker_order_id, lease_owner, not_before > now() FROM outbox WHERE intent_id=%s",
        (intent_id,),
    ).fetchone()
    keys = ["state", "attempts", "broker_order_id", "lease_owner", "waiting"]
    return None if r is None else dict(zip(keys, r, strict=True))


def events(conn, intent_id="i-1"):
    return [e for (e,) in conn.execute("SELECT event FROM order_events WHERE intent_id=%s ORDER BY id", (intent_id,))]


def step(conn, broker_url, wid="w1", timeout_s=2.0, lease_s=10):
    """Claim one row and process it. Returns the claimed intent_id or None."""
    c = worker.claim_one(conn, wid, lease_s)
    if c is None:
        return None
    worker.process(conn, c, BrokerClient(broker_url, timeout_s=timeout_s), wid)
    return c.intent_id


def submit(conn, i=None, a=None, p=None, c=None):
    return gate.submit_intent(conn, i or intent(), a or account(), p or policy(), c or ctx())


# --- the gate writes intent, decisions and outbox row together --------------------------------------

def test_allowed_intent_gets_one_pending_outbox_row(conn):
    result = submit(conn)
    assert result.allowed
    assert row(conn)["state"] == "pending"
    n = conn.execute("SELECT count(*) FROM guard_decisions WHERE intent_id='i-1'").fetchone()[0]
    from orderproof.guards import REGISTRY

    assert n == len(result.decisions) == len(REGISTRY)


def test_blocked_intent_is_recorded_with_reasons_but_never_queued(conn):
    result = submit(conn, i=intent(symbol="TSLA"))
    assert not result.allowed
    assert row(conn) is None
    bad = conn.execute("SELECT guard FROM guard_decisions WHERE intent_id='i-1' AND NOT ok").fetchall()
    assert ("allowed_assets",) in bad


def test_submitting_the_same_intent_twice_queues_it_once(conn):
    submit(conn)
    submit(conn)
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


def test_same_intent_id_with_different_content_is_refused(conn):
    submit(conn)
    with pytest.raises(gate.IntentConflict):
        submit(conn, i=intent(qty=D("3")))


def test_client_order_id_is_deterministic_from_intent_id():
    assert gate.client_order_id("i-1") == gate.client_order_id("i-1")
    assert gate.client_order_id("i-1") != gate.client_order_id("i-2")
    assert len(gate.client_order_id("i-1")) <= 48


# --- the worker -------------------------------------------------------------------------------

def test_happy_path_sends_once_and_records_the_broker_id(conn, broker):
    submit(conn)
    assert step(conn, broker) == "i-1"
    r = row(conn)
    assert r["state"] == "acked" and r["broker_order_id"].startswith("sim-")
    assert step(conn, broker) is None  # nothing left to claim
    assert sim_stats(broker)["post_requests"] == 1


def test_timeout_after_broker_accepted_is_reconciled_without_a_resend(conn, broker):
    faults(broker, hold_after_accept_s=1.0, hold_after_accept_count=1, dedupe=False)
    submit(conn)
    step(conn, broker, timeout_s=0.2)
    assert row(conn)["state"] == "unknown"
    conn.execute("UPDATE outbox SET not_before = now()")  # skip the backoff wait
    step(conn, broker)
    assert row(conn)["state"] == "acked"
    s = sim_stats(broker)
    assert s["post_requests"] == 1, "a doubtful send must be looked up, not resent"
    assert s["accepted"] == 1
    assert "reconciled_found" in events(conn)


def test_unknown_and_not_at_broker_is_sent_again(conn, broker):
    faults(broker, fail_5xx_next=1)
    submit(conn)
    step(conn, broker)
    assert row(conn)["state"] == "unknown"
    conn.execute("UPDATE outbox SET not_before = now()")
    step(conn, broker)
    assert row(conn)["state"] == "acked"
    assert sim_stats(broker)["accepted"] == 1
    assert "reconciled_not_found" in events(conn)


def test_unknown_stays_unknown_while_the_broker_cannot_be_asked(conn, broker):
    from tests.conftest import free_port

    submit(conn)
    dead = f"http://127.0.0.1:{free_port()}"
    step(conn, dead, timeout_s=0.3)
    assert row(conn)["state"] == "unknown"
    conn.execute("UPDATE outbox SET not_before = now()")
    step(conn, dead, timeout_s=0.3)  # lookup fails too: must not guess
    assert row(conn)["state"] == "unknown"
    assert sim_stats(broker)["post_requests"] == 0


def test_rate_limit_waits_for_retry_after(conn, broker):
    faults(broker, rate_limit_per_s=1)
    httpx.post(f"{broker}/v2/orders", json={"client_order_id": "x", "symbol": "AAPL", "side": "buy", "qty": "1"})
    submit(conn)
    step(conn, broker)
    r = row(conn)
    assert r["state"] == "pending" and r["waiting"], "a 429 is 'not taken': wait, then send normally"
    assert step(conn, broker) is None, "not claimable before Retry-After"


def test_reject_is_final_and_never_retried(conn, broker):
    faults(broker, reject_symbols=["AAPL"])
    submit(conn)
    step(conn, broker)
    assert row(conn)["state"] == "rejected"
    conn.execute("UPDATE outbox SET not_before = now()")
    assert step(conn, broker) is None


def test_a_row_held_by_a_live_lease_is_not_claimable(conn, broker):
    submit(conn)
    assert worker.claim_one(conn, "w1", 30) is not None
    assert worker.claim_one(conn, "w2", 30) is None


def test_an_abandoned_send_is_reconciled_after_its_lease_expires(conn, broker):
    """A worker claimed the row, sent the order, then died before recording anything."""
    submit(conn)
    c = worker.claim_one(conn, "w-dead", 30)
    BrokerClient(broker).submit(c.broker_request)  # the dead worker's send reached the broker
    conn.execute("UPDATE outbox SET lease_until = now() - interval '1 second'")
    faults(broker, dedupe=False)  # prove the outbox, not the broker's dedupe, prevents the second order
    assert step(conn, broker, wid="w2") == "i-1"
    assert row(conn)["state"] == "acked"
    assert sim_stats(broker)["accepted"] == 1


def test_a_late_write_from_a_worker_that_lost_its_lease_is_ignored(conn, broker):
    submit(conn)
    slow = worker.claim_one(conn, "w-slow", 30)
    conn.execute("UPDATE outbox SET lease_until = now() - interval '1 second'")
    step(conn, broker, wid="w-fast")  # takes over and finishes
    assert row(conn)["state"] == "acked"
    # w-slow wakes up and tries to record a (stale) outcome
    worker.process(conn, slow, BrokerClient(broker), "w-slow")
    r = row(conn)
    assert r["state"] == "acked" and r["lease_owner"] is None
    assert "stale_write_ignored" in events(conn)
    assert sim_stats(broker)["accepted"] == 1


def test_partial_fill_is_acked_with_the_broker_status(conn, broker):
    faults(broker, partial_fill_ratio="0.5")
    submit(conn)
    step(conn, broker)
    st = conn.execute("SELECT broker_status FROM outbox").fetchone()[0]
    assert st == "partially_filled"


def test_event_trail_tells_the_story(conn, broker):
    submit(conn)
    step(conn, broker)
    assert events(conn) == ["gated", "claimed", "sent", "acked"]


def test_blocked_intent_event_trail(conn):
    submit(conn, i=replace(intent(), symbol="TSLA"))
    assert events(conn) == ["blocked"]


def test_overnight_signal_in_queue_mode_waits_for_the_regular_open(conn, broker):
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from orderproof.models import Quote

    night = __import__("datetime").datetime(2026, 12, 7, 22, 0, tzinfo=ZoneInfo("America/New_York"))
    q = {"AAPL": Quote("AAPL", D("199.98"), D("200.02"), night - timedelta(seconds=1))}
    result = submit(conn, i=intent(signal_ts=night - timedelta(seconds=2)), c=ctx(now=night, quotes=q))
    assert result.allowed
    send_at = conn.execute("SELECT not_before FROM outbox").fetchone()[0]
    assert send_at.astimezone(ZoneInfo("America/New_York")).isoformat() == "2026-12-08T09:30:00-05:00"
    req = conn.execute("SELECT broker_request FROM outbox").fetchone()[0]
    assert req["session"] == "regular"


# --- orders in flight count against the limits --------------------------------------------------------

def test_orders_in_flight_count_against_the_position_limit(conn):
    """Splitting one big order into small ones must not get around the limits. Each $400 AAPL order passes on
    its own; together they may not exceed 20% of $10,000 = $2,000. The 6th is blocked. (Empty account: with the
    default $1,200 of MSFT, the 30% Technology sector limit would bite first, at the 5th order.)"""
    results = [submit(conn, i=intent(intent_id=f"s-{n}"), a=account(positions={})) for n in range(6)]
    assert [r.allowed for r in results] == [True] * 5 + [False]
    assert "position_limit" in results[5].blocked_by


def test_rejected_orders_stop_counting(conn, broker):
    faults(broker, reject_symbols=["AAPL"])
    for n in range(5):
        submit(conn, i=intent(intent_id=f"s-{n}"))
    while step(conn, broker):
        pass
    assert submit(conn, i=intent(intent_id="s-next")).allowed


def test_concurrent_gate_calls_for_one_account_cannot_both_use_the_same_headroom(dburl):
    """Two processes gate orders for the same account at the same moment. A per-account lock serialises them,
    so between them they never exceed the limit."""
    import subprocess
    import sys

    code = (
        "import sys, psycopg; from orderproof import gate; from tests.factories import *; "
        "conn = psycopg.connect(sys.argv[1], autocommit=True); "
        "r = [gate.submit_intent(conn, intent(intent_id=f'{sys.argv[2]}-{n}'), account(positions={}), policy(), "
        "ctx()).allowed "
        "for n in range(5)]; print(sum(r))"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, dburl, tag], stdout=subprocess.PIPE, text=True)
             for tag in ("a", "b", "c")]
    allowed = sum(int(p.communicate(timeout=60)[0].strip()) for p in procs)
    assert allowed == 5  # $2,000 of headroom / $400 per order, across all three processes


# --- found in a review before applying (see BUG_LOG) --------------------------------------------------

def _real_now():
    from datetime import UTC, datetime

    return datetime.now(UTC)


def test_an_accepted_but_unfilled_order_still_counts_against_the_limit(conn, broker):
    """A resting limit order is acked but not filled, so it is in no position snapshot. It must keep counting:
    two $1,800 orders against a $2,000 position cap is $3,600, whatever the snapshot's time."""
    faults(broker, rest_orders=True)
    p = policy(max_order_notional=D("5000"))
    a = account(positions={})
    assert submit(conn, i=intent(intent_id="A", qty=D("9")), a=a, p=p).allowed
    step(conn, broker)
    assert conn.execute("SELECT state, broker_status FROM outbox").fetchone() == ("acked", "new")
    later = replace(a, as_of=_real_now())  # positions read after A was acked: A is open, not in them
    assert "position_limit" in submit(conn, i=intent(intent_id="B", qty=D("9")), a=later, p=p).blocked_by


def test_once_filled_and_in_the_snapshot_an_order_stops_counting(conn, broker):
    from orderproof.models import Position

    faults(broker, rest_orders=True)
    p = policy(max_order_notional=D("5000"), cooldown_seconds=0)
    assert submit(conn, i=intent(intent_id="A", qty=D("9")), a=account(positions={}), p=p).allowed
    step(conn, broker)
    cid = conn.execute("SELECT client_order_id FROM outbox").fetchone()[0]
    httpx.post(f"{broker}/sim/orders/{cid}/fill").raise_for_status()
    assert worker.refresh_status(conn, BrokerClient(broker), "w1") == 1
    assert conn.execute("SELECT broker_status, broker_filled_qty FROM outbox").fetchone() == ("filled", D("9"))
    # Heard of the fill a minute ago, by the database clock; the positions were read now and hold the 9 shares.
    # A must not be counted a second time on top of them.
    conn.execute("UPDATE outbox SET broker_status_at = now() - interval '60 s'")
    db_now = conn.execute("SELECT now()").fetchone()[0]
    snap = account(positions={"AAPL": Position(D("9"), D("200"), "Technology")}, as_of=db_now)
    assert submit(conn, i=intent(intent_id="B", qty=D("0.5")), a=snap, p=p).allowed


def test_a_cancelled_resting_order_stops_counting(conn, broker):
    faults(broker, rest_orders=True)
    p = policy(max_order_notional=D("5000"))
    assert submit(conn, i=intent(intent_id="A", qty=D("9")), a=account(positions={}), p=p).allowed
    step(conn, broker)
    cid = conn.execute("SELECT client_order_id FROM outbox").fetchone()[0]
    httpx.post(f"{broker}/sim/orders/{cid}/cancel").raise_for_status()
    worker.refresh_status(conn, BrokerClient(broker), "w1")
    assert submit(conn, i=intent(intent_id="B", qty=D("9")), a=account(positions={}), p=p).allowed


def test_uncounted_qty_rules():
    from datetime import timedelta

    from orderproof.gate import uncounted_qty

    t, q = _real_now(), D("10")
    assert uncounted_qty("pending", q, None, None, None, t) == q
    assert uncounted_qty("acked", q, "new", D("0"), t, t) == q                          # resting: all open
    assert uncounted_qty("acked", q, "partially_filled", D("4"), t, t + timedelta(1)) == D("6")  # fill is in snapshot
    assert uncounted_qty("acked", q, "partially_filled", D("4"), t, t - timedelta(1)) == q        # fill is not yet
    assert uncounted_qty("acked", q, "filled", q, t, t + timedelta(1)) == 0
    assert uncounted_qty("acked", q, "filled", q, t, None) == q                         # no snapshot time: count it
    assert uncounted_qty("acked", q, "filled", q, t, t + timedelta(seconds=1)) == q     # within clock skew: count it
    assert uncounted_qty("acked", q, "canceled", D("0"), t, t) == 0


def test_a_broker_ack_without_an_order_id_is_treated_as_unknown_not_a_crash(conn, broker):
    faults(broker, ack_without_id=True)
    submit(conn)
    step(conn, broker)
    assert row(conn)["state"] == "unknown"
    assert "ack_without_order_id" in events(conn)
    faults(broker, ack_without_id=False)
    conn.execute("UPDATE outbox SET not_before = now()")
    step(conn, broker)  # reconcile: the broker has it
    assert row(conn)["state"] == "acked" and sim_stats(broker)["post_requests"] == 1


# --- queued orders are gated again at the open -------------------------------------------------------

def _night():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from orderproof.models import Quote

    night = datetime(2026, 12, 7, 22, 0, tzinfo=ZoneInfo("America/New_York"))
    return night, {"AAPL": Quote("AAPL", D("199.98"), D("200.02"), night - timedelta(seconds=1))}


def _open(bid="199.98", ask="200.02"):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from orderproof.models import Quote

    t = datetime(2026, 12, 8, 9, 30, tzinfo=ZoneInfo("America/New_York"))
    return ctx(now=t, quotes={"AAPL": Quote("AAPL", D(bid), D(ask), t - timedelta(seconds=1))})


def test_a_queued_order_is_not_claimed_by_any_worker(conn, broker):
    from datetime import timedelta

    night, q = _night()
    assert submit(conn, i=intent(signal_ts=night - timedelta(seconds=2)), c=ctx(now=night, quotes=q)).allowed
    assert row(conn)["state"] == "queued"
    conn.execute("UPDATE outbox SET not_before = now() - interval '1 s'")  # even when its time has come
    assert worker.claim_one(conn, "w1", 10) is None


def test_at_the_open_a_queued_order_is_released_when_it_still_passes(conn, broker):
    from datetime import timedelta

    night, q = _night()
    submit(conn, i=intent(signal_ts=night - timedelta(seconds=2)), c=ctx(now=night, quotes=q))
    assert gate.release_queued(conn, account(), policy(), _open()) == [("i-1", True)]
    assert row(conn)["state"] == "pending"
    rounds = conn.execute("SELECT count(DISTINCT round) FROM guard_decisions").fetchone()[0]
    assert rounds == 2  # the overnight decision and the one at the open, both on the receipt
    step(conn, broker)
    assert row(conn)["state"] == "acked"


def test_at_the_open_a_queued_order_is_cancelled_if_the_account_changed(conn):
    """Queued at 10 PM inside the limits. By 9:30 AM the daily loss limit is hit: it must not be sent."""
    from datetime import timedelta

    night, q = _night()
    submit(conn, i=intent(signal_ts=night - timedelta(seconds=2)), c=ctx(now=night, quotes=q))
    losing = account(equity=D("9400"))
    assert gate.release_queued(conn, losing, policy(), _open()) == [("i-1", False)]
    assert row(conn)["state"] == "cancelled"
    assert "cancelled_at_release" in events(conn)


def test_at_the_open_a_queued_order_is_cancelled_on_a_wide_quote(conn):
    from datetime import timedelta

    night, q = _night()
    submit(conn, i=intent(signal_ts=night - timedelta(seconds=2)), c=ctx(now=night, quotes=q))
    assert gate.release_queued(conn, account(), policy(), _open(bid="196.00", ask="204.00")) == [("i-1", False)]


def test_a_released_order_does_not_count_against_itself(conn):
    """6 AAPL = $1,200, inside the $2,000 position cap. While queued it counts as in flight; at its own release it
    must be left out of that count, or it meets itself: $2,400 > $2,000 and a valid order is cancelled."""
    from datetime import timedelta

    night, q = _night()
    p = policy(max_order_notional=D("5000"))
    a = account(positions={})
    assert submit(conn, i=intent(qty=D("6"), signal_ts=night - timedelta(seconds=2)), a=a, p=p,
                  c=ctx(now=night, quotes=q)).allowed
    assert gate.release_queued(conn, a, p, _open()) == [("i-1", True)]


def test_release_before_the_open_leaves_the_order_queued(conn):
    from datetime import timedelta

    night, q = _night()
    submit(conn, i=intent(signal_ts=night - timedelta(seconds=2)), c=ctx(now=night, quotes=q))
    assert gate.release_queued(conn, account(), policy(), ctx(now=night + timedelta(hours=1), quotes=q)) == []
    assert row(conn)["state"] == "queued"


def test_queued_orders_count_against_the_limits(conn):
    from datetime import timedelta

    night, q = _night()
    c = ctx(now=night, quotes=q)
    results = [submit(conn, i=intent(intent_id=f"n-{k}", signal_ts=night - timedelta(seconds=2)),
                      a=account(positions={}), c=c) for k in range(6)]
    assert [r.allowed for r in results] == [True] * 5 + [False]
