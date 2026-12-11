"""Co-invest fan-out: one leader order becomes one order per follower, sized to the follower's account.

Rules from Conviction's public Co-invest post: copies are sized proportionally, anything under $1 is placed
as $1, and futures copies become micro contracts.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import httpx
import pytest

from orderproof import fanout, worker
from orderproof.broker_client import BrokerClient
from orderproof.models import Position
from tests.factories import NOW, account, ctx, policy

# --- sizing (pure) -------------------------------------------------------------------------------


def test_equity_copy_is_proportional_to_equity():
    s = fanout.size_copy(asset_class="equity", symbol="AAPL", leader_notional=D("1000"), leader_equity=D("100000"),
                         follower_equity=D("25000"), price=D("200"))
    assert s.symbol == "AAPL" and s.notional == D("250.00") and s.qty == D("1.2500")


def test_tiny_copy_is_placed_as_one_dollar():
    s = fanout.size_copy(asset_class="equity", symbol="AAPL", leader_notional=D("100"), leader_equity=D("100000"),
                         follower_equity=D("500"), price=D("200"))
    assert s.notional == D("1.00") and s.qty == D("0.0050")
    assert "minimum" in s.note


def test_quantity_rounds_down_never_up():
    s = fanout.size_copy(asset_class="equity", symbol="AAPL", leader_notional=D("100"), leader_equity=D("300"),
                         follower_equity=D("100"), price=D("3"))
    assert s.qty * D("3") <= s.notional


def test_futures_copy_becomes_micro_contracts():
    # Leader buys 3 ES (E-mini S&P, $50/point) on a $300k account. A $50k follower's proportional share is
    # 0.5 ES = 5 MES (Micro E-mini, $5/point).
    s = fanout.size_copy(asset_class="future", symbol="ES", leader_qty=D("3"), leader_equity=D("300000"),
                         follower_equity=D("50000"))
    assert (s.symbol, s.qty) == ("MES", D("5"))


def test_futures_copy_too_small_for_one_micro_is_skipped():
    s = fanout.size_copy(asset_class="future", symbol="ES", leader_qty=D("1"), leader_equity=D("1000000"),
                         follower_equity=D("50000"))
    assert s.qty == 0 and s.skip and "micro" in s.note


def test_futures_without_a_known_micro_are_skipped_not_guessed():
    s = fanout.size_copy(asset_class="future", symbol="ZB", leader_qty=D("2"), leader_equity=D("100000"),
                         follower_equity=D("100000"))
    assert s.skip


# --- the fan-out itself (database + broker simulators) ----------------------------------------------

pytestmark_db = pytest.mark.db


def followers():
    return [
        fanout.Follower("f-alpaca", account(account_id="f-alpaca", equity=D("20000"), start_of_day_equity=D("20000")),
                        policy(), broker="alpaca"),
        fanout.Follower("f-webull", account(account_id="f-webull", equity=D("10000"), start_of_day_equity=D("10000")),
                        policy(), broker="webull"),
        fanout.Follower("f-small", account(account_id="f-small", equity=D("8000"), start_of_day_equity=D("8000")),
                        policy(), broker="alpaca"),
    ]


LEADER = fanout.LeaderOrder(signal_id="sig-1", symbol="AAPL", asset_class="equity", sector="Technology",
                            side="buy", notional=D("5000"), leader_equity=D("100000"), limit_price=D("200.00"),
                            signal_ts=NOW - timedelta(seconds=1))


@pytestmark_db
def test_one_order_per_follower_even_if_the_fanout_runs_twice(conn):
    first = fanout.fan_out(conn, LEADER, followers(), ctx())
    second = fanout.fan_out(conn, LEADER, followers(), ctx())
    assert [r.intent_id for r in first] == [r.intent_id for r in second]
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 3
    ids = {r[0] for r in conn.execute("SELECT intent_id FROM outbox")}
    assert ids == {"sig-1:f-alpaca", "sig-1:f-webull", "sig-1:f-small"}


@pytestmark_db
def test_each_follower_is_gated_by_their_own_limits(conn):
    tight = fanout.Follower("f-tight", account(account_id="f-tight"), policy(allowed_symbols=frozenset({"MSFT"})),
                            broker="alpaca")
    out = fanout.fan_out(conn, LEADER, [*followers(), tight], ctx())
    by_id = {r.follower_id: r for r in out}
    assert not by_id["f-tight"].allowed and "allowed_assets" in by_id["f-tight"].blocked_by
    assert all(by_id[f].allowed for f in ("f-alpaca", "f-webull", "f-small"))


@pytestmark_db
def test_one_brokers_outage_does_not_block_the_others(conn, broker):
    from tests.conftest import free_port

    fanout.fan_out(conn, LEADER, followers(), ctx())
    dead = f"http://127.0.0.1:{free_port()}"  # "webull" is down
    clients = {"alpaca": BrokerClient(broker), "webull": BrokerClient(dead, timeout_s=0.3)}
    for _ in range(6):  # each worker only claims rows for its own broker
        for name, client in clients.items():
            c = worker.claim_one(conn, f"w-{name}", 10, broker=name)
            if c:
                worker.process(conn, c, client, f"w-{name}")
    status = {s["follower_id"]: s["state"] for s in fanout.status(conn, "sig-1")}
    assert status == {"f-alpaca": "acked", "f-small": "acked", "f-webull": "unknown"}
    assert httpx.get(f"{broker}/sim/stats").json()["accepted"] == 2


@pytestmark_db
def test_status_report_shows_partial_failure_and_blocked_followers(conn, broker):
    tight = fanout.Follower("f-tight", account(account_id="f-tight"), policy(allowed_symbols=frozenset({"MSFT"})),
                            broker="alpaca")
    fanout.fan_out(conn, LEADER, [*followers(), tight], ctx())
    rows = {s["follower_id"]: s for s in fanout.status(conn, "sig-1")}
    assert rows["f-tight"]["state"] == "blocked" and "allowed_assets" in rows["f-tight"]["detail"]
    assert rows["f-alpaca"]["state"] == "pending"
    assert rows["f-small"]["qty"] == "2.0000"  # leader puts 5% of equity in: 5% of $8,000 = $400 = 2 shares


@pytestmark_db
def test_a_copy_is_never_visible_to_another_brokers_worker(conn):
    """The broker used to be set by an UPDATE after the gate committed, so for a moment the row was claimable by
    a 'default' worker. It is now written in the gate's own transaction. This test checks the end state only;
    it does not reproduce the race (see BUG_LOG, M7)."""
    fanout.fan_out(conn, LEADER, followers(), ctx())
    assert worker.claim_one(conn, "w-default", 10, broker="default") is None
    brokers = dict(conn.execute("SELECT intent_id, broker FROM outbox").fetchall())
    assert brokers == {"sig-1:f-alpaca": "alpaca", "sig-1:f-small": "alpaca", "sig-1:f-webull": "webull"}


# --- found in a review before applying (see BUG_LOG) --------------------------------------------------

def test_sell_half_sells_half_of_the_followers_own_position():
    """Conviction: "They later sell half the position. You sell half of yours." The follower's account has
    doubled since the buy; sizing by account ratio would sell the whole $100 position."""
    s = fanout.size_reduction(asset_class="equity", symbol="AAPL", fraction=D("0.5"), follower_qty=D("0.5"),
                              price=D("200"))
    assert s.qty == D("0.2500") and not s.skip


def test_a_reduction_never_sells_more_than_the_follower_holds():
    s = fanout.size_reduction(asset_class="equity", symbol="AAPL", fraction=D("0.5"), follower_qty=D("0.004"),
                              price=D("200"))  # half is $0.40: raised toward $1, but capped at the $0.80 held
    assert s.qty == D("0.004")


def test_a_futures_reduction_is_whole_contracts():
    s = fanout.size_reduction(asset_class="future", symbol="MES", fraction=D("0.5"), follower_qty=D("5"),
                              price=D("6000"))
    assert s.qty == D("2")


@pytestmark_db
def test_fan_out_reduces_each_followers_own_position(conn):
    holder = fanout.Follower("f-h", account(account_id="f-h", positions={
        "AAPL": Position(D("1.2"), D("200"), "Technology")}), policy(), broker="alpaca")
    empty = fanout.Follower("f-e", account(account_id="f-e", positions={}), policy(), broker="alpaca")
    sell = replace(LEADER, signal_id="sig-sell", side="sell", notional=None, reduce_fraction=D("0.5"))
    out = {r.follower_id: r for r in fanout.fan_out(conn, sell, [holder, empty], ctx())}
    assert out["f-h"].allowed
    assert conn.execute("SELECT payload->>'qty' FROM order_intents WHERE intent_id='sig-sell:f-h'").fetchone()[0] \
        == "0.6000"
    assert not out["f-e"].allowed and out["f-e"].blocked_by == ["sizing"]


@pytestmark_db
def test_a_stale_leader_signal_is_stale_for_every_follower(conn):
    stale = replace(LEADER, signal_id="sig-old", signal_ts=NOW - timedelta(minutes=10))
    out = fanout.fan_out(conn, stale, followers(), ctx())
    assert all(not r.allowed and "signal_fresh" in r.blocked_by for r in out)


@pytestmark_db
def test_a_leader_order_without_a_limit_price_is_refused_for_everyone_not_crashed_on(conn):
    bad = replace(LEADER, signal_id="sig-bad", limit_price=None)
    out = fanout.fan_out(conn, bad, followers(), ctx())
    assert [r.blocked_by for r in out] == [["leader_order"]] * 3
    assert conn.execute("SELECT count(*) FROM order_intents").fetchone()[0] == 0


@pytestmark_db
def test_an_approved_copy_still_goes_to_the_followers_broker(conn):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from orderproof import gate
    from orderproof.approvals import Approver, Verifier

    f = fanout.Follower("f-w", account(account_id="f-w", positions={}), policy(require_approval=True), "webull")
    [r] = fanout.fan_out(conn, LEADER, [f], ctx())
    assert "approval_required" in r.blocked_by
    payload = conn.execute("SELECT payload FROM order_intents WHERE intent_id=%s", (r.intent_id,)).fetchone()[0]
    i = gate.intent_from_payload(payload)
    key = Ed25519PrivateKey.generate()
    token = Approver(key).issue(i.intent_id, gate.order_hash(i), "follower", now=NOW, ttl=timedelta(minutes=5))
    assert gate.submit_approved(conn, i, token, Verifier(key.public_key()), f.account, f.policy, ctx()).allowed
    assert conn.execute("SELECT broker FROM outbox WHERE intent_id=%s", (r.intent_id,)).fetchone()[0] == "webull"


@pytestmark_db
def test_status_matches_the_signal_id_exactly_not_as_a_pattern(conn):
    fanout.fan_out(conn, LEADER, followers(), ctx())
    fanout.fan_out(conn, replace(LEADER, signal_id="sig_1"), followers(), ctx())  # '_' is a LIKE wildcard
    assert {s["follower_id"] for s in fanout.status(conn, "sig_1")} == {"f-alpaca", "f-webull", "f-small"}
    assert len(fanout.status(conn, "sig-1")) == 3
