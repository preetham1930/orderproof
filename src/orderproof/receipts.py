"""Order receipts: for any order, sent or blocked, everything needed to explain it afterwards.

Conviction's 23/5 page says "every order comes with the reason it was placed". A receipt holds the order as
proposed, its content hash, the signal time, every guard decision in every round, the routing, any redeemed
approval, and every event with its time and actor, ending with the broker's answer.

    python -m orderproof.receipts <intent_id>
"""

from __future__ import annotations

import json
import sys

import psycopg


def receipt(conn: psycopg.Connection, intent_id: str) -> dict | None:
    head = conn.execute(
        "SELECT payload, order_hash, allowed, created_at FROM order_intents WHERE intent_id = %s", (intent_id,)
    ).fetchone()
    if head is None:
        return None
    payload, order_hash, allowed, created_at = head
    rounds: dict[int, list] = {}
    for rnd, guard, ok, reason in conn.execute(
        "SELECT round, guard, ok, reason FROM guard_decisions WHERE intent_id = %s ORDER BY round, seq", (intent_id,)
    ):
        rounds.setdefault(rnd, []).append({"guard": guard, "ok": ok, "reason": reason})
    events = [
        {"at": at.isoformat(), "actor": actor, "event": event, "detail": detail}
        for at, actor, event, detail in conn.execute(
            "SELECT at, actor, event, detail FROM order_events WHERE intent_id = %s ORDER BY id", (intent_id,)
        )
    ]
    ob = conn.execute(
        "SELECT state, broker, client_order_id, broker_order_id, broker_status, attempts, last_error,"
        " broker_filled_qty"
        " FROM outbox WHERE intent_id = %s", (intent_id,)
    ).fetchone()
    approvals = [
        {"approver": a, "redeemed_at": t.isoformat()}
        for a, t in conn.execute(
            "SELECT approver, redeemed_at FROM approval_redemptions WHERE intent_id = %s ORDER BY redeemed_at",
            (intent_id,),
        )
    ]
    routing = next((e["detail"].get("routing") for e in events if e["event"] in ("gated", "queued")), None)
    return {
        "intent_id": intent_id,
        "order": payload,
        "order_hash": order_hash,
        "signal_ts": payload.get("signal_ts"),
        "recorded_at": created_at.isoformat(),
        "outcome": ob[0] if ob else "blocked",
        "decisions": [{"round": r, "guards": g} for r, g in sorted(rounds.items())],
        "routing": routing,
        "approvals": approvals,
        "broker": None if ob is None else {
            "name": ob[1], "client_order_id": ob[2], "order_id": ob[3], "status": ob[4], "attempts": ob[5],
            "last_error": ob[6], "filled_qty": None if ob[7] is None else str(ob[7]),
            "simulated": True,  # this build only ever talks to orderproof.broker_sim
        },
        "events": events,
    }


def main() -> None:
    import os

    url = os.environ.get("ORDERPROOF_DB_URL", "postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof")
    with psycopg.connect(url) as conn:
        r = receipt(conn, sys.argv[1])
    print(json.dumps(r, indent=2, default=str) if r else f"no order {sys.argv[1]!r}")


if __name__ == "__main__":
    main()
