"""The broker client must classify every response into something the worker can act on safely.

The dangerous case is "unknown": the request may or may not have reached the broker. The client must never
call that a failure (which invites a blind resend) or a success (which may hide a missing order).
"""

import httpx

from orderproof.broker_client import BrokerClient


def order(cid="c-1", **kw):
    return {"client_order_id": cid, "symbol": "AAPL", "side": "buy", "qty": "2", "type": "limit",
            "limit_price": "200.00", "time_in_force": "day", **kw}


def faults(url, **kw):
    httpx.post(f"{url}/sim/faults", json=kw).raise_for_status()


def stats(url):
    return httpx.get(f"{url}/sim/stats").json()


def test_accepted(broker):
    r = BrokerClient(broker).submit(order())
    assert r.kind == "accepted"
    assert r.order["client_order_id"] == "c-1"
    assert r.order["simulated"] is True


def test_same_client_order_id_twice_is_a_duplicate_not_a_second_order(broker):
    c = BrokerClient(broker)
    first = c.submit(order())
    second = c.submit(order())
    assert second.kind == "duplicate"
    assert second.order["id"] == first.order["id"]
    assert stats(broker)["accepted"] == 1


def test_timeout_after_the_broker_accepted_is_unknown_not_failed(broker):
    faults(broker, hold_after_accept_s=1.0)
    r = BrokerClient(broker, timeout_s=0.2).submit(order())
    assert r.kind == "unknown"
    # ...and the broker did take it: this is why "unknown" must be reconciled, never resent blindly.
    found = BrokerClient(broker).lookup("c-1")
    assert found.kind == "found"


def test_rate_limited_carries_retry_after(broker):
    faults(broker, rate_limit_per_s=1)  # bucket holds 1 token: the second request in a row gets 429
    c = BrokerClient(broker)
    first, second = c.submit(order("c-1")), c.submit(order("c-2"))
    assert first.kind == "accepted"
    assert second.kind == "rate_limited"
    assert 0 < second.retry_after_s <= 1.0
    assert c.lookup("c-2").kind == "not_found"  # a 429 means the order was not taken


def test_reject_is_final(broker):
    faults(broker, reject_symbols=["AAPL"])
    r = BrokerClient(broker).submit(order())
    assert r.kind == "rejected"
    assert "AAPL" in r.reason


def test_server_error_is_unknown(broker):
    faults(broker, fail_5xx_next=1)
    assert BrokerClient(broker).submit(order()).kind == "unknown"


def test_connection_refused_is_unknown():
    from tests.conftest import free_port

    r = BrokerClient(f"http://127.0.0.1:{free_port()}", timeout_s=0.5).submit(order())
    assert r.kind == "unknown"


def test_lookup_not_found(broker):
    assert BrokerClient(broker).lookup("never-sent").kind == "not_found"


def test_lookup_when_broker_unreachable_is_unknown():
    from tests.conftest import free_port

    assert BrokerClient(f"http://127.0.0.1:{free_port()}", timeout_s=0.5).lookup("x").kind == "unknown"


def test_partial_fill_is_reported(broker):
    faults(broker, partial_fill_ratio="0.5")
    r = BrokerClient(broker).submit(order(qty="3"))
    assert r.kind == "accepted"
    assert r.order["status"] == "partially_filled"
    assert r.order["filled_qty"] == "1.5000"


def test_with_broker_dedupe_switched_off_a_resend_creates_a_second_order(broker):
    # Used by the chaos tests (M4) to prove the outbox alone prevents duplicates, without leaning on the
    # broker's own client_order_id check.
    faults(broker, dedupe=False)
    c = BrokerClient(broker)
    assert c.submit(order()).kind == "accepted"
    assert c.submit(order()).kind == "accepted"
    assert stats(broker)["client_ids_with_more_than_one_order"] == 1


def test_every_response_is_labelled_as_simulated(broker):
    r = httpx.get(f"{broker}/sim/health")
    assert r.headers["X-Simulator"] == "orderproof-broker-sim"


def test_simulator_refuses_a_market_order_in_the_overnight_session(broker):
    r = BrokerClient(broker).submit(order(type="market", limit_price=None, session="overnight"))
    assert r.kind == "rejected"
