"""Order receipts: every order, sent or blocked, can say why. The record can be added to, never edited."""

import psycopg
import pytest
from fastapi.testclient import TestClient

from orderproof import gate, receipts, worker
from orderproof.broker_client import BrokerClient
from tests.factories import account, ctx, intent, policy

pytestmark = pytest.mark.db


def test_receipt_for_a_sent_order_tells_the_whole_story(conn, broker):
    gate.submit_intent(conn, intent(), account(), policy(), ctx())
    c = worker.claim_one(conn, "w1", 10)
    worker.process(conn, c, BrokerClient(broker), "w1")
    r = receipts.receipt(conn, "i-1")
    assert r["order"]["symbol"] == "AAPL" and r["order"]["qty"] == "2"
    assert r["order_hash"] == gate.order_hash(intent())
    assert r["outcome"] == "acked" and r["broker"]["order_id"].startswith("sim-")
    assert r["broker"]["simulated"] is True
    assert all(d["ok"] for d in r["decisions"][0]["guards"])
    assert [e["event"] for e in r["events"]] == ["gated", "claimed", "sent", "acked"]
    assert r["signal_ts"] and r["routing"]["session"] == "regular"


def test_receipt_for_a_blocked_order_says_which_rule_and_why(conn):
    gate.submit_intent(conn, intent(symbol="TSLA"), account(), policy(), ctx())
    r = receipts.receipt(conn, "i-1")
    assert r["outcome"] == "blocked"
    failed = [d for d in r["decisions"][0]["guards"] if not d["ok"]]
    assert {"guard": "allowed_assets", "ok": False, "reason": "TSLA not on the allowed list"} in failed


def test_unknown_receipt_is_none(conn):
    assert receipts.receipt(conn, "nope") is None


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE order_events SET event = 'acked'",
        "DELETE FROM order_events",
        "UPDATE guard_decisions SET ok = true",
        "DELETE FROM guard_decisions",
        "UPDATE order_intents SET payload = '{}'::jsonb",
        "UPDATE order_intents SET order_hash = 'x'",
        "DELETE FROM order_intents",
        "TRUNCATE order_events",
    ],
)
def test_the_record_cannot_be_edited_or_deleted(conn, sql):
    gate.submit_intent(conn, intent(symbol="TSLA"), account(), policy(), ctx())
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute(sql)


def test_api_serves_receipts(conn, dburl, monkeypatch):
    from orderproof import api

    gate.submit_intent(conn, intent(), account(), policy(), ctx())
    monkeypatch.setenv("ORDERPROOF_DB_URL", dburl)
    monkeypatch.setenv("ORDERPROOF_API_TOKEN", "test-token")
    auth = {"Authorization": "Bearer test-token"}
    with TestClient(api.app) as client:
        assert client.get("/healthz").json()["ok"] is True
        body = client.get("/v1/orders/i-1/receipt", headers=auth).json()
        assert body["intent_id"] == "i-1"
        assert client.get("/v1/orders/missing/receipt", headers=auth).status_code == 404


def test_api_refuses_receipts_without_the_right_token(conn, dburl, monkeypatch):
    """Receipts hold account ids and orders: no token, a wrong token, or no token configured all mean no."""
    from orderproof import api

    gate.submit_intent(conn, intent(), account(), policy(), ctx())
    monkeypatch.setenv("ORDERPROOF_DB_URL", dburl)
    monkeypatch.setenv("ORDERPROOF_API_TOKEN", "test-token")
    with TestClient(api.app) as client:
        assert client.get("/v1/orders/i-1/receipt").status_code == 401
        assert client.get("/v1/orders/i-1/receipt", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.get("/v1/orders/i-1/receipt", headers={"Authorization": "test-token"}).status_code == 401
        monkeypatch.delenv("ORDERPROOF_API_TOKEN")
        assert client.get("/v1/orders/i-1/receipt",
                          headers={"Authorization": "Bearer test-token"}).status_code == 503
