"""Co-invest fan-out: one leader order becomes exactly one gated order per follower.

Sizing rules come from Conviction's public Co-invest post: a new position is proportional to the follower's
account, anything under $1 is placed as $1, futures copies become micro contracts, and when the trader "sells
half the position, you sell half of yours". Everything else here is my design:
- The copy's intent_id is "<signal_id>:<follower_id>". Running the fan-out again, after a crash or by
  mistake, produces the same ids, and the gate's idempotent insert makes it a no-op. One follower, one order.
- Each copy goes through the full gate with the follower's own account and policy. A copy blocked for one
  follower is recorded with its reasons and does not affect the others; nor does an error in one follower.
- A copy carries the leader's signal time, so the freshness guard sees how old the signal really is.
- Each copy is tagged with the follower's broker, and workers claim only their own broker's rows, so one
  broker's outage stalls only its own followers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal

import psycopg

from . import gate
from .models import AccountState, MarketContext, OrderIntent, Policy

MIN_COPY_NOTIONAL = Decimal("1.00")
EQUITY_QTY_STEP = Decimal("0.0001")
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
    """Size a copy that opens or adds to a position: proportional to the follower's account."""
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
    qty = (notional / price).quantize(EQUITY_QTY_STEP, rounding=ROUND_DOWN)
    return CopySize(symbol, qty, notional, qty <= 0, note)


def size_reduction(*, asset_class: str, symbol: str, fraction: Decimal, follower_qty: Decimal,
                   price: Decimal) -> CopySize:
    """Size a copy that reduces a position: the same fraction of the follower's OWN position.

    Conviction: "They later sell half the position. You sell half of yours." Sizing a sell by account ratio
    instead goes wrong as soon as the follower's account has grown or shrunk since the buy: it can sell the
    whole position on a "sell half", or more than the follower holds. The $1 minimum still applies, but never
    beyond the whole position."""
    held = abs(follower_qty)
    if held == 0:
        return CopySize(symbol, Decimal(0), None, True, "no position to reduce")
    if asset_class == "future":
        n = (held * fraction).to_integral_value(rounding=ROUND_DOWN)
        if n < 1:
            return CopySize(symbol, Decimal(0), None, True, f"{fraction:%} of {held} {symbol} is under one contract")
        return CopySize(symbol, n, None, False, f"{fraction:%} of {held} {symbol}")
    qty = (held * fraction).quantize(EQUITY_QTY_STEP, rounding=ROUND_DOWN)
    note = f"{fraction:%} of the follower's {held} {symbol}"
    if qty * price < MIN_COPY_NOTIONAL:
        qty = min(held, (MIN_COPY_NOTIONAL / price).quantize(EQUITY_QTY_STEP, rounding=ROUND_DOWN))
        note += "; under $1: placed at the $1 minimum, capped at the whole position"
    return CopySize(symbol, qty, (qty * price).quantize(Decimal("0.01")), qty <= 0, note)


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
    # When the leader's signal fired. Copies carry it, so the freshness guard judges the signal, not the copy.
    signal_ts: datetime = field(kw_only=True)
    # Set when the leader reduces a position: the share of the leader's position being closed (0 < f <= 1).
    # Each follower then reduces the same share of their own position. None = opening or adding.
    reduce_fraction: Decimal | None = field(default=None, kw_only=True)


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


def leader_problem(leader: LeaderOrder) -> str | None:
    """A reason the leader order can't be copied at all, or None. Checked once, before any follower."""
    if leader.limit_price is None or not leader.limit_price.is_finite() or leader.limit_price <= 0:
        return "leader order has no positive limit price; copies are limit orders and are sized from it"
    if not isinstance(leader.signal_ts, datetime) or leader.signal_ts.tzinfo is None:
        return "leader order has no timezone-aware signal time"
    if leader.reduce_fraction is not None:
        f = leader.reduce_fraction
        if not (isinstance(f, Decimal) and f.is_finite() and 0 < f <= 1):
            return f"reduce_fraction must be in (0, 1], got {f!r}"
    elif leader.asset_class == "future":
        if leader.qty is None or leader.qty <= 0:
            return "futures leader order needs a positive qty"
    elif leader.notional is None or not leader.notional.is_finite() or leader.notional <= 0:
        return "leader order needs a positive notional"
    return None


def _follower_symbol(leader: LeaderOrder) -> str:
    if leader.asset_class == "future" and leader.symbol in MICROS:
        return MICROS[leader.symbol][0]
    return leader.symbol


def fan_out(conn: psycopg.Connection, leader: LeaderOrder, followers: list[Follower],
            c: MarketContext) -> list[CopyResult]:
    out = []
    problem = leader_problem(leader)
    for f in followers:
        iid = f"{leader.signal_id}:{f.follower_id}"
        if problem:
            out.append(CopyResult(f.follower_id, iid, False, ["leader_order"], problem))
            continue
        try:
            if leader.reduce_fraction is not None:
                sym = _follower_symbol(leader)
                pos = f.account.positions.get(sym)
                held = pos.qty if pos else Decimal(0)
                reducing = (held > 0 and leader.side == "sell") or (held < 0 and leader.side == "buy")
                size = (size_reduction(asset_class=leader.asset_class, symbol=sym, fraction=leader.reduce_fraction,
                                       follower_qty=held, price=leader.limit_price) if reducing
                        else CopySize(sym, Decimal(0), None, True, "follower has no position on that side to reduce"))
            else:
                size = size_copy(asset_class=leader.asset_class, symbol=leader.symbol,
                                 leader_equity=leader.leader_equity, follower_equity=f.account.equity,
                                 leader_notional=leader.notional, leader_qty=leader.qty, price=leader.limit_price)
            if size.skip:
                out.append(CopyResult(f.follower_id, iid, False, ["sizing"], size.note))
                continue
            i = OrderIntent(intent_id=iid, account_id=f.account.account_id, symbol=size.symbol,
                            asset_class=leader.asset_class, side=leader.side, qty=size.qty, order_type="limit",
                            limit_price=leader.limit_price, sector=leader.sector, signal_ts=leader.signal_ts)
            result = gate.submit_intent(conn, i, f.account, f.policy, c, broker=f.broker)
            out.append(CopyResult(f.follower_id, iid, result.allowed, result.blocked_by, size.note))
        except Exception as e:  # noqa: BLE001 - one follower's failure must not stop the others
            out.append(CopyResult(f.follower_id, iid, False, ["error"], f"{type(e).__name__}: {e}"))
    return out


def status(conn: psycopg.Connection, signal_id: str) -> list[dict]:
    """One row per follower: where their copy is now. Blocked copies show why."""
    prefix = f"{signal_id}:"
    rows = conn.execute(
        """SELECT i.intent_id, i.payload->>'qty', o.state, o.broker, o.broker_order_id,
                  (SELECT string_agg(guard || ': ' || reason, '; ') FROM guard_decisions g
                    WHERE g.intent_id = i.intent_id AND NOT g.ok
                      AND g.round = (SELECT max(round) FROM guard_decisions WHERE intent_id = i.intent_id))
           FROM order_intents i LEFT JOIN outbox o USING (intent_id)
           WHERE left(i.intent_id, length(%s)) = %s ORDER BY i.intent_id""",
        (prefix, prefix),
    ).fetchall()
    return [
        {"follower_id": iid[len(prefix):], "qty": qty, "state": state or "blocked", "broker": broker,
         "broker_order_id": boid, "detail": why or ""}
        for iid, qty, state, broker, boid, why in rows
    ]
