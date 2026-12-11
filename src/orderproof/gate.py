"""The gate: run the guards, then write the intent, every decision and (only if allowed) the outbox row in one
transaction. Nothing reaches a broker except through an outbox row, and no outbox row exists without a
complete set of 'yes' decisions stored next to it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import datetime
from decimal import Decimal

import psycopg
from psycopg.types.json import Jsonb

from . import guards, session
from .approvals import ApprovalRejected, Verifier
from .models import AccountState, Decision, GateResult, MarketContext, OrderIntent, Policy


class IntentConflict(Exception):
    """The same intent_id was submitted again with different content."""


def _jsonable(x):
    if isinstance(x, Decimal):
        return str(x)
    if isinstance(x, datetime):
        return x.isoformat()
    raise TypeError(f"not serialisable: {type(x).__name__}")


def payload_of(i: OrderIntent) -> dict:
    return json.loads(json.dumps(asdict(i), default=_jsonable))


def order_hash(i: OrderIntent) -> str:
    canonical = json.dumps(asdict(i), default=_jsonable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def client_order_id(intent_id: str) -> str:
    """Same intent, same id, on every attempt and every worker. The broker rejects a reused id."""
    return "op-" + hashlib.sha256(intent_id.encode()).hexdigest()[:32]


def broker_request(i: OrderIntent, trading_session: str = "regular") -> dict:
    return {
        "client_order_id": client_order_id(i.intent_id),
        "symbol": i.symbol,
        "side": i.side,
        "qty": str(i.qty),
        "type": i.order_type,
        "limit_price": None if i.limit_price is None else str(i.limit_price),
        "stop_price": None if i.stop_price is None else str(i.stop_price),
        "time_in_force": "day",
        "session": trading_session,  # the simulator enforces overnight = limit only, like the exchanges
    }


def _record(conn, i: OrderIntent, p: Policy, c: MarketContext, result: GateResult, h: str, round_: int,
            extra_event: str | None = None, broker: str = "default") -> None:
    """Write one round of decisions and, if allowed, the outbox row. Caller holds the transaction."""
    conn.cursor().executemany(
        "INSERT INTO guard_decisions (intent_id, round, seq, guard, ok, reason) VALUES (%s, %s, %s, %s, %s, %s)",
        [(i.intent_id, round_, n, d.guard, d.ok, d.reason) for n, d in enumerate(result.decisions)],
    )
    detail = {"blocked_by": result.blocked_by, "order_hash": h, "round": round_}
    if result.allowed:
        r = session.route(i, p, c.now)  # cannot raise here: session_rules already ran it and said yes
        req = broker_request(i, r.session)
        conn.execute(
            "INSERT INTO outbox (intent_id, client_order_id, broker_request, state, not_before, broker)"
            " VALUES (%s, %s, %s, 'pending', COALESCE(%s, now()), %s)",
            (i.intent_id, req["client_order_id"], Jsonb(req), r.send_at, broker),
        )
        conn.execute("UPDATE order_intents SET allowed = true WHERE intent_id = %s", (i.intent_id,))
        event = "gated"
        detail["routing"] = {"session": r.session, "send_at": r.send_at.isoformat() if r.send_at else None,
                             "reason": r.reason}
    else:
        event = "blocked"
    if extra_event:
        conn.execute("INSERT INTO order_events (intent_id, actor, event) VALUES (%s, 'gate', %s)",
                     (i.intent_id, extra_event))
    conn.execute(
        "INSERT INTO order_events (intent_id, actor, event, detail) VALUES (%s, 'gate', %s, %s)",
        (i.intent_id, event, Jsonb(detail)),
    )


def submit_intent(
    conn: psycopg.Connection, i: OrderIntent, a: AccountState, p: Policy, c: MarketContext, broker: str = "default"
) -> GateResult:
    """`broker` names the broker this account trades through; it is written with the outbox row, in the same
    transaction, so no worker for another broker can ever see the row."""
    result = guards.evaluate(i, a, p, c)
    h = order_hash(i)
    with conn.transaction():
        inserted = conn.execute(
            "INSERT INTO order_intents (intent_id, account_id, payload, order_hash, allowed)"
            " VALUES (%s, %s, %s, %s, false) ON CONFLICT (intent_id) DO NOTHING RETURNING intent_id",
            (i.intent_id, i.account_id, Jsonb(payload_of(i)), h),
        ).fetchone()
        if inserted is None:  # seen before: idempotent if identical, an error if not
            (stored_hash,) = conn.execute(
                "SELECT order_hash FROM order_intents WHERE intent_id = %s", (i.intent_id,)
            ).fetchone()
            if stored_hash != h:
                raise IntentConflict(f"intent {i.intent_id} already exists with different content")
            rows = conn.execute(
                "SELECT guard, ok, reason FROM guard_decisions WHERE intent_id = %s"
                " AND round = (SELECT max(round) FROM guard_decisions WHERE intent_id = %s) ORDER BY seq",
                (i.intent_id, i.intent_id),
            ).fetchall()
            return GateResult(tuple(Decision(*r) for r in rows), expected_guards=len(rows))
        _record(conn, i, p, c, result, h, round_=1, broker=broker)
    return result


def submit_approved(conn: psycopg.Connection, i: OrderIntent, token: str, verifier: Verifier,
                    a: AccountState, p: Policy, c: MarketContext) -> GateResult:
    """Redeem an approval for an intent that was blocked waiting for one, and gate it again.

    The approval satisfies `approval_required` only. Every other guard runs again on the account and market
    as they are now, so an approval given at 10:00 does not push an order through a limit hit at 10:05.
    Raises ApprovalRejected if the token is bad, used, expired or for a different order.
    """
    h = order_hash(i)
    with conn.transaction():
        row = conn.execute(
            "SELECT order_hash, allowed FROM order_intents WHERE intent_id = %s FOR UPDATE", (i.intent_id,)
        ).fetchone()
        if row is None:
            raise ApprovalRejected(f"unknown order {i.intent_id}: submit it before approving it")
        stored_hash, already_allowed = row
        if stored_hash != h:
            raise ApprovalRejected("order content differs from the order that was submitted")
        claims = verifier.verify(token, intent_id=i.intent_id, order_hash=h, now=c.now)
        used = conn.execute(
            "INSERT INTO approval_redemptions (nonce, intent_id, order_hash, approver) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (nonce) DO NOTHING RETURNING nonce",
            (claims.nonce, i.intent_id, h, claims.approver),
        ).fetchone()
        if used is None:
            raise ApprovalRejected("token already used")
        if already_allowed:
            raise ApprovalRejected("order is already queued; nothing to approve")
        result = guards.evaluate(i, a, p, replace(c, approved_intents=c.approved_intents | {i.intent_id}))
        (last_round,) = conn.execute(
            "SELECT coalesce(max(round), 0) FROM guard_decisions WHERE intent_id = %s", (i.intent_id,)
        ).fetchone()
        _record(conn, i, p, c, result, h, round_=last_round + 1, extra_event="approval_redeemed")
    return result
