"""Co-invest fan-out: one leader order becomes exactly one gated order per follower.

Sizing rules come from Conviction's public Co-invest post: proportional to the follower's account, anything
under $1 is placed as $1, and futures copies become micro contracts. Everything else here is my design:
- The copy's intent_id is "<signal_id>:<follower_id>". Running the fan-out again, after a crash or by
  mistake, produces the same ids, and the gate's idempotent insert makes it a no-op. One follower, one order.
- Each copy goes through the full gate with the follower's own account and policy. A copy blocked for one
  follower is recorded with its reasons and does not affect the others.
- Each copy is tagged with the follower's broker, and workers claim only their own broker's rows, so one
  broker's outage stalls only its own followers.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

import psycopg

from . import gate
from .models import AccountState, MarketContext, OrderIntent, Policy

MIN_COPY_NOTIONAL = Decimal("1.00")
# Full-size future -> (micro future, how many micros equal one full contract). Public contract specs:
# E-mini S&P $50/pt vs Micro $5/pt; Nasdaq-100 $20 vs $2; crude 1,000 bbl vs 100; gold 100 oz vs 10.
MICROS = {"ES": ("MES", 10), "NQ": ("MNQ", 10), "CL": ("MCL", 10), "GC": ("MGC", 10)}


@dataclass(frozen=True)
class CopySize:
    symbol: str
    qty: Decimal
    notional: Decimal | None
    skip: bool = False
    note: str = ""


def size_copy(*, asset_class: str, symbol: str, leader_equity: Decimal, follower_equity: Decimal,
              leader_notional: Decimal | None = None, leader_qty: Decimal | None = None,
              price: Decimal | None = None) -> CopySize:
    if leader_equity <= 0 or follower_equity <= 0:
        return CopySize(symbol, Decimal(0), None, True, "non-positive equity")
    ratio = follower_equity / leader_equity
    if asset_class == "future":
        if symbol not in MICROS:
            return CopySize(symbol, Decimal(0), None, True, f"no micro contract known for {symbol}; not guessed")
        micro, per_full = MICROS[symbol]
        n = (leader_qty * ratio * per_full).to_integral_value(rounding=ROUND_DOWN)
        if n < 1:
            return CopySize(micro, Decimal(0), None, True, f"share is {leader_qty * ratio} {symbol}: under one micro")
        return CopySize(micro, n, None, False, f"{leader_qty * ratio} {symbol} -> {n} {micro}")
    notional = (leader_notional * ratio).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    note = "proportional"
    if notional < MIN_COPY_NOTIONAL:
        notional, note = MIN_COPY_NOTIONAL, "under $1: placed at the $1 minimum"
    qty = (notional / price).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    return CopySize(symbol, qty, notional, qty <= 0, note)


@dataclass(frozen=True)
class LeaderOrder:
    signal_id: str
    symbol: str
    asset_class: str
    sector: str
    side: str
    leader_equity: Decimal
    notional: Decimal | None = None
    qty: Decimal | None = None  # futures
    limit_price: Decimal | None = None


@dataclass(frozen=True)
class Follower:
    follower_id: str
    account: AccountState
    policy: Policy
    broker: str


@dataclass(frozen=True)
class CopyResult:
    follower_id: str
    intent_id: str
    allowed: bool
    blocked_by: list[str]
    note: str


def fan_out(conn: psycopg.Connection, leader: LeaderOrder, followers: list[Follower],
            c: MarketContext) -> list[CopyResult]:
    out = []
    for f in followers:
        size = size_copy(asset_class=leader.asset_class, symbol=leader.symbol, leader_equity=leader.leader_equity,
                         follower_equity=f.account.equity, leader_notional=leader.notional, leader_qty=leader.qty,
                         price=leader.limit_price)
        iid = f"{leader.signal_id}:{f.follower_id}"
        if size.skip:
            out.append(CopyResult(f.follower_id, iid, False, ["sizing"], size.note))
            continue
        i = OrderIntent(intent_id=iid, account_id=f.account.account_id, symbol=size.symbol,
                        asset_class=leader.asset_class, side=leader.side, qty=size.qty, order_type="limit",
                        limit_price=leader.limit_price, sector=leader.sector, signal_ts=c.now)
        result = gate.submit_intent(conn, i, f.account, f.policy, c, broker=f.broker)
        out.append(CopyResult(f.follower_id, iid, result.allowed, result.blocked_by, size.note))
    return out


def status(conn: psycopg.Connection, signal_id: str) -> list[dict]:
    """One row per follower: where their copy is now. Blocked copies show why."""
    rows = conn.execute(
        """SELECT i.intent_id, i.payload->>'qty', o.state, o.broker, o.broker_order_id,
                  (SELECT string_agg(guard || ': ' || reason, '; ') FROM guard_decisions g
                    WHERE g.intent_id = i.intent_id AND NOT g.ok
                      AND g.round = (SELECT max(round) FROM guard_decisions WHERE intent_id = i.intent_id))
           FROM order_intents i LEFT JOIN outbox o USING (intent_id)
           WHERE i.intent_id LIKE %s ORDER BY i.intent_id""",
        (f"{signal_id}:%",),
    ).fetchall()
    return [
        {"follower_id": iid.split(":", 1)[1], "qty": qty, "state": state or "blocked", "broker": broker,
         "broker_order_id": boid, "detail": why or ""}
        for iid, qty, state, broker, boid, why in rows
    ]
