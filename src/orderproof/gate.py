"""The gate: run the guards, then write the intent, every decision and (only if allowed) the outbox row in one
transaction. Nothing reaches a broker except through an outbox row, and no outbox row exists without a
complete set of 'yes' decisions stored next to it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal

import psycopg
from psycopg.types.json import Jsonb

from . import guards, session
from .approvals import ApprovalRejected, Verifier
from .models import AccountState, Decision, GateResult, MarketContext, OrderIntent, Policy, Position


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


def intent_from_payload(d: dict) -> OrderIntent:
    """The inverse of `payload_of`: the stored order, exactly as it was gated (same content hash)."""
    def dec(v):
        return None if v is None else Decimal(v)

    return OrderIntent(
        intent_id=d["intent_id"], account_id=d["account_id"], symbol=d["symbol"], asset_class=d["asset_class"],
        side=d["side"], qty=Decimal(d["qty"]), order_type=d["order_type"],
        signal_ts=datetime.fromisoformat(d["signal_ts"]), sector=d.get("sector"),
        limit_price=dec(d.get("limit_price")), stop_price=dec(d.get("stop_price")),
    )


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


def _decisions(conn, i: OrderIntent, result: GateResult, round_: int) -> None:
    conn.cursor().executemany(
        "INSERT INTO guard_decisions (intent_id, round, seq, guard, ok, reason) VALUES (%s, %s, %s, %s, %s, %s)",
        [(i.intent_id, round_, n, d.guard, d.ok, d.reason) for n, d in enumerate(result.decisions)],
    )


def _event(conn, intent_id: str, event: str, detail: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO order_events (intent_id, actor, event, detail) VALUES (%s, 'gate', %s, %s)",
        (intent_id, event, Jsonb(detail or {})),
    )


def _record(conn, i: OrderIntent, p: Policy, c: MarketContext, result: GateResult, h: str, round_: int,
            extra_event: str | None = None, broker: str = "default") -> None:
    """Write one round of decisions and, if allowed, the outbox row. Caller holds the transaction.

    An order that may go now is 'pending'. One routed to a later session is 'queued': no worker claims it, and
    `release_queued` gates it again when its time comes."""
    _decisions(conn, i, result, round_)
    detail = {"blocked_by": result.blocked_by, "order_hash": h, "round": round_}
    if result.allowed:
        r = session.route(i, p, c.now)  # cannot raise here: session_rules already ran it and said yes
        req = broker_request(i, r.session)
        conn.execute(
            "INSERT INTO outbox (intent_id, client_order_id, broker_request, state, not_before, broker)"
            " VALUES (%s, %s, %s, %s, COALESCE(%s, now()), %s)",
            (i.intent_id, req["client_order_id"], Jsonb(req), "pending" if r.send_at is None else "queued",
             r.send_at, broker),
        )
        conn.execute("UPDATE order_intents SET allowed = true WHERE intent_id = %s", (i.intent_id,))
        event = "gated" if r.send_at is None else "queued"
        detail["routing"] = {"session": r.session, "send_at": r.send_at.isoformat() if r.send_at else None,
                             "reason": r.reason}
    else:
        event = "blocked"
    if extra_event:
        _event(conn, i.intent_id, extra_event)
    _event(conn, i.intent_id, event, detail)


IN_FLIGHT_SQL = """
SELECT i.payload->>'symbol', i.payload->>'side', i.payload->>'qty', i.payload->>'sector',
       i.payload->>'limit_price', i.payload->>'stop_price', o.intent_id,
       o.state, o.broker_status, o.broker_filled_qty, o.broker_status_at
FROM outbox o JOIN order_intents i USING (intent_id)
WHERE i.account_id = %(acct)s
  AND o.state IN ('queued', 'pending', 'sending', 'unknown', 'acked')
  AND o.intent_id IS DISTINCT FROM %(exclude)s
"""

# Broker statuses after which nothing more of the order can fill.
DONE_STATUSES = frozenset({"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced"})
# The time we heard of a fill comes from the database clock; the snapshot's as_of from whoever read the positions.
# Two clocks can disagree by a little, so a fill counts as "in the snapshot" only if we heard of it at least this
# long before the snapshot. Erring the other way would let an order fall out of the limits; this way it is counted
# twice for a moment, which can only block, never let through.
CLOCK_SKEW = timedelta(seconds=2)


class InFlightUnpriced(Exception):
    pass


def uncounted_qty(state: str, qty: Decimal, status: str | None, filled: Decimal | None,
                  status_at: datetime | None, as_of: datetime | None) -> Decimal:
    """How much of one let-through order is NOT already in the account snapshot's positions.

    Not yet acked (queued, pending, sending, unknown): all of it.
    Acked: what is still open at the broker (nothing once the broker says it is done), plus what filled after
    the snapshot was taken. A resting limit order is acked but unfilled, so it counts in full until it fills or
    is cancelled: "acked" is not "filled". With no `as_of`, every fill is assumed to be missing from the snapshot.
    """
    if state != "acked":
        return qty
    filled = filled or Decimal(0)
    open_qty = Decimal(0) if status in DONE_STATUSES else max(qty - filled, Decimal(0))
    unseen_fill = filled if (as_of is None or status_at is None or status_at > as_of - CLOCK_SKEW) else Decimal(0)
    return open_qty + unseen_fill


def with_in_flight(conn, a: AccountState, c: MarketContext, exclude: str | None = None) -> AccountState:
    """The account as it will be once every order already let through is filled.

    Without this, one big order split into many small ones passes every per-order limit (found by the red
    team, M8). Rejected and cancelled orders stop counting; `uncounted_qty` decides for orders the broker has.
    An in-flight order that can't be valued makes the gate block. `exclude` leaves out the order being gated
    again (a queued order at its release), which would otherwise count against itself.
    """
    positions = dict(a.positions)
    rows = conn.execute(IN_FLIGHT_SQL, {"acct": a.account_id, "exclude": exclude})
    for sym, side, qty, sector, limit, stop, iid, state, status, filled, status_at in rows:
        q = uncounted_qty(state, Decimal(qty), status, filled, status_at, a.as_of)
        if q == 0:
            continue
        price = Decimal(limit) if limit else Decimal(stop) if stop else None
        if price is None and sym in c.quotes:
            quote = c.quotes[sym]
            price = quote.ask if side == "buy" else quote.bid
        if price is None:
            raise InFlightUnpriced(f"in-flight order {iid} for {sym} has no price and no quote")
        cur = positions.get(sym)
        delta = q if side == "buy" else -q
        positions[sym] = Position(
            qty=(cur.qty if cur else Decimal(0)) + delta,
            price=cur.price if cur else price,
            sector=cur.sector if cur else (sector or "UNKNOWN"),
        )
    return replace(a, positions=positions)


def _evaluate(conn, i: OrderIntent, a: AccountState, p: Policy, c: MarketContext,
              exclude: str | None = None) -> GateResult:
    try:
        return guards.evaluate(i, with_in_flight(conn, a, c, exclude), p, c)
    except InFlightUnpriced as e:
        return GateResult((Decision("in_flight_exposure", False, str(e)),), expected_guards=1)


def _lock_account(conn, account_id: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(account_id),))


def submit_intent(
    conn: psycopg.Connection, i: OrderIntent, a: AccountState, p: Policy, c: MarketContext, broker: str = "default"
) -> GateResult:
    """Gate one order. Inside one transaction, under a per-account lock:
    1. If this intent_id was seen before: return the stored result (or refuse if the content changed).
    2. Add every order already let through for this account (and not rejected) to its positions.
    3. Run the guards; record the intent (with its broker), every decision and, if allowed, the outbox row.
    The lock means two gate calls for one account can't both spend the same headroom.
    `broker` is stored with the intent, so every later step (approval, release) sends it to the same broker."""
    h = order_hash(i)
    with conn.transaction():
        _lock_account(conn, i.account_id)
        seen = conn.execute("SELECT order_hash FROM order_intents WHERE intent_id = %s", (i.intent_id,)).fetchone()
        if seen is not None:
            if seen[0] != h:
                raise IntentConflict(f"intent {i.intent_id} already exists with different content")
            rows = conn.execute(
                "SELECT guard, ok, reason FROM guard_decisions WHERE intent_id = %s"
                " AND round = (SELECT max(round) FROM guard_decisions WHERE intent_id = %s) ORDER BY seq",
                (i.intent_id, i.intent_id),
            ).fetchall()
            return GateResult(tuple(Decision(*r) for r in rows), expected_guards=len(rows))
        result = _evaluate(conn, i, a, p, c)
        conn.execute(
            "INSERT INTO order_intents (intent_id, account_id, payload, order_hash, allowed, broker)"
            " VALUES (%s, %s, %s, %s, false, %s)",
            (i.intent_id, i.account_id, Jsonb(payload_of(i)), h, broker),
        )
        _record(conn, i, p, c, result, h, round_=1, broker=broker)
    return result


def _next_round(conn, intent_id: str) -> int:
    (last,) = conn.execute(
        "SELECT coalesce(max(round), 0) FROM guard_decisions WHERE intent_id = %s", (intent_id,)
    ).fetchone()
    return last + 1


def submit_approved(conn: psycopg.Connection, i: OrderIntent, token: str, verifier: Verifier,
                    a: AccountState, p: Policy, c: MarketContext) -> GateResult:
    """Redeem an approval for an intent that was blocked waiting for one, and gate it again.

    The approval satisfies `approval_required` only. Every other guard runs again on the account and market
    as they are now, so an approval given at 10:00 does not push an order through a limit hit at 10:05.
    The order goes to the broker stored with the intent at its first submit, never to a default.
    Raises ApprovalRejected if the token is bad, used, expired or for a different order.
    """
    h = order_hash(i)
    with conn.transaction():
        _lock_account(conn, i.account_id)
        row = conn.execute(
            "SELECT order_hash, allowed, broker FROM order_intents WHERE intent_id = %s FOR UPDATE", (i.intent_id,)
        ).fetchone()
        if row is None:
            raise ApprovalRejected(f"unknown order {i.intent_id}: submit it before approving it")
        stored_hash, already_allowed, broker = row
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
        approved_ctx = replace(c, approved_intents=c.approved_intents | {i.intent_id})
        result = _evaluate(conn, i, a, p, approved_ctx)
        _record(conn, i, p, c, result, h, round_=_next_round(conn, i.intent_id), extra_event="approval_redeemed",
                broker=broker)
    return result


def release_queued(conn: psycopg.Connection, a: AccountState, p: Policy, c: MarketContext) -> list[tuple[str, bool]]:
    """At the open (or the next session start), gate every queued order of this account again, then release it.

    An order queued at 10 PM was checked against the account, limits and quotes of 10 PM. By 9:30 AM those may
    all have changed, so the order is not sent on a decision made hours earlier. Each due order is re-run
    through every guard on the account and market as they are now (a new round in its receipt), with two
    differences: signal freshness counts as already checked (it was, when the order was queued), and an approval
    redeemed earlier still counts. Allowed: the row becomes 'pending' with the session that is open now.
    Blocked: 'cancelled', with the reasons. Call it with a fresh account snapshot; the workers can't, because
    they don't hold account or market data. Returns (intent_id, released) for each due order, oldest first.
    """
    out = []
    with conn.transaction():
        _lock_account(conn, a.account_id)
        due = conn.execute(
            """SELECT o.intent_id, i.payload, i.order_hash, o.broker_request FROM outbox o
               JOIN order_intents i USING (intent_id)
               WHERE i.account_id = %s AND o.state = 'queued' AND o.not_before <= %s
               ORDER BY o.not_before, o.created_at FOR UPDATE OF o""",
            (a.account_id, c.now),
        ).fetchall()
        for intent_id, payload, h, req in due:
            i = intent_from_payload(payload)
            approved = conn.execute(
                "SELECT 1 FROM approval_redemptions WHERE intent_id = %s AND order_hash = %s LIMIT 1", (intent_id, h)
            ).fetchone() is not None
            rc = replace(c, released_intents=c.released_intents | {intent_id},
                         approved_intents=c.approved_intents | ({intent_id} if approved else set()))
            r = session.route(i, p, c.now)
            if r.ok and r.send_at is not None:
                continue  # its session isn't open yet (called too early): leave it queued, record nothing
            result = _evaluate(conn, i, a, p, rc, exclude=intent_id)
            _decisions(conn, i, result, _next_round(conn, intent_id))
            if result.allowed:
                conn.execute(
                    "UPDATE outbox SET state = 'pending', not_before = now(), broker_request = %s, updated_at = now()"
                    " WHERE intent_id = %s",
                    (Jsonb({**req, "session": r.session}), intent_id),
                )
                _event(conn, intent_id, "released", {"session": r.session})
                out.append((intent_id, True))
            else:
                why = result.blocked_by
                conn.execute(
                    "UPDATE outbox SET state = 'cancelled', last_error = %s, updated_at = now() WHERE intent_id = %s",
                    ("blocked at release: " + ", ".join(why), intent_id),
                )
                _event(conn, intent_id, "cancelled_at_release", {"blocked_by": why})
                out.append((intent_id, False))
    return out
