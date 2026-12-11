"""Deterministic guardrails.

Each guard is a pure function (intent, account, policy, context) -> Decision. No I/O, no clock reads,
no randomness, no model calls: the same inputs always give the same answer, which is what makes them
testable and what "deterministic guardrails" has to mean.

Fail closed, three ways:
1. A guard that lacks the data it needs (no quote, unknown sector, symbol missing from the earnings
   calendar) blocks.
2. A guard that raises blocks: `evaluate` turns the exception into a "no".
3. An order is allowed only if *every* registered guard ran and said yes. Zero guards means no order.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import session
from .models import (
    ASSET_CLASSES,
    ORDER_TYPES,
    SIDES,
    AccountState,
    Decision,
    GateResult,
    MarketContext,
    OrderIntent,
    Policy,
    Position,
)

ET = ZoneInfo("America/New_York")
SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-/]{0,20}$")
FUTURE_SKEW = timedelta(seconds=1)  # a signal stamped later than now + 1 s is treated as bad data

Guard = Callable[[OrderIntent, AccountState, Policy, MarketContext], Decision]


# --- helpers -----------------------------------------------------------------------------------

def _dec(x) -> bool:
    return isinstance(x, Decimal) and x.is_finite()


def _pos_dec(x) -> bool:
    return _dec(x) and x > 0


def _aware(x) -> bool:
    return isinstance(x, datetime) and x.tzinfo is not None and x.utcoffset() is not None


def _current_qty(i: OrderIntent, a: AccountState) -> Decimal:
    p = a.positions.get(i.symbol)
    return p.qty if p is not None else Decimal(0)


def _post_qty(i: OrderIntent, a: AccountState) -> Decimal:
    cur = _current_qty(i, a)
    return cur + i.qty if i.side == "buy" else cur - i.qty


def _increases_exposure(i: OrderIntent, a: AccountState) -> bool:
    """True if the order adds risk: a bigger position, or one that crosses zero (long 10, sell 15 = short 5 is a
    new short, not a smaller position)."""
    cur, post = _current_qty(i, a), _post_qty(i, a)
    flips = cur != 0 and post != 0 and (cur > 0) != (post > 0)
    return flips or abs(post) > abs(cur)


def order_price(i: OrderIntent, c: MarketContext) -> Decimal | None:
    """The price used for every money check. Limit price if given, else the stop price, else the
    side of the quote the order would actually hit (ask for a buy, bid for a sell). None = unknown."""
    if i.limit_price is not None:
        return i.limit_price
    if i.stop_price is not None:
        return i.stop_price
    q = c.quotes.get(i.symbol)
    if q is None:
        return None
    return q.ask if i.side == "buy" else q.bid


def _ok(name: str, reason: str = "ok") -> Decision:
    return Decision(name, True, reason)


def _no(name: str, reason: str) -> Decision:
    return Decision(name, False, reason)


# --- the guards --------------------------------------------------------------------------------

def well_formed(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """R1: an order with the wrong symbol, side, quantity or price shape never reaches a broker."""
    n = "well_formed"
    if not (isinstance(i.intent_id, str) and i.intent_id and isinstance(i.account_id, str) and i.account_id):
        return _no(n, "missing intent_id or account_id")
    if i.account_id != a.account_id:
        return _no(n, f"order is for account {i.account_id!r}, state is for {a.account_id!r}")
    if not (isinstance(i.symbol, str) and SYMBOL_RE.match(i.symbol)):
        return _no(n, f"bad symbol {i.symbol!r}")
    if i.side not in SIDES:
        return _no(n, f"bad side {i.side!r}")
    if i.asset_class not in ASSET_CLASSES:
        return _no(n, f"bad asset class {i.asset_class!r}")
    if not _pos_dec(i.qty):
        return _no(n, f"quantity must be a positive Decimal, got {i.qty!r}")
    if i.order_type not in ORDER_TYPES:
        return _no(n, f"bad order type {i.order_type!r}")
    needs_limit = i.order_type in ("limit", "stop_limit")
    needs_stop = i.order_type in ("stop", "stop_limit")
    if needs_limit != (i.limit_price is not None) or (needs_limit and not _pos_dec(i.limit_price)):
        return _no(n, f"{i.order_type} order with limit_price {i.limit_price!r}")
    if needs_stop != (i.stop_price is not None) or (needs_stop and not _pos_dec(i.stop_price)):
        return _no(n, f"{i.order_type} order with stop_price {i.stop_price!r}")
    if not _aware(i.signal_ts) or not _aware(c.now):
        return _no(n, "timestamps must be timezone-aware datetimes")
    if not (_pos_dec(a.equity) and _dec(a.start_of_day_equity) and a.start_of_day_equity >= 0):
        return _no(n, f"account equity unusable: {a.equity!r} / start of day {a.start_of_day_equity!r}")
    for sym, pos in a.positions.items():
        if not (isinstance(pos, Position) and _dec(pos.qty) and _pos_dec(pos.price)):
            return _no(n, f"position {sym!r} unusable: {pos!r}")
    return _ok(n)


def signal_fresh(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """R5: data that arrives after the decision should have been made is not a reason to trade."""
    n = "signal_fresh"
    if i.intent_id in c.released_intents:
        # Released at the open: freshness was checked when the order was queued (round 1 of its receipt). The
        # queue exists because the signal fired outside regular hours, so its age now is not a reason to drop it.
        return _ok(n, "checked when the order was queued")
    age = c.now - i.signal_ts
    if age < -FUTURE_SKEW:
        return _no(n, f"signal timestamp is {-age.total_seconds():.1f} s in the future")
    if age.total_seconds() > p.max_signal_age_seconds:
        return _no(n, f"signal is {age.total_seconds():.1f} s old, max {p.max_signal_age_seconds} s")
    return _ok(n, f"signal age {age.total_seconds():.1f} s")


def max_order_notional(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "max_order_notional"
    price = order_price(i, c)
    if price is None:
        return _no(n, "no price to value the order (no limit price and no quote)")
    notional = i.qty * price
    if notional > p.max_order_notional:
        return _no(n, f"notional {notional} > max {p.max_order_notional}")
    return _ok(n, f"notional {notional}")


def daily_loss_limit(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """Once today's loss reaches the limit, no new risk. Reducing a position is still allowed."""
    n = "daily_loss_limit"
    loss = a.start_of_day_equity - a.equity
    if loss >= p.daily_loss_limit and _increases_exposure(i, a):
        return _no(n, f"today's loss {loss} has reached the limit {p.daily_loss_limit}")
    return _ok(n, f"today's loss {loss}")


def account_stop(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """The stop for the whole account halts every order, sells included, until a human resets it."""
    n = "account_stop"
    if a.equity <= p.account_stop_equity:
        return _no(n, f"equity {a.equity} at or below account stop {p.account_stop_equity}")
    return _ok(n)


def allowed_assets(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "allowed_assets"
    if i.asset_class not in p.allowed_asset_classes:
        return _no(n, f"asset class {i.asset_class} not allowed")
    if i.symbol not in p.allowed_symbols:
        return _no(n, f"{i.symbol} not on the allowed list")
    return _ok(n)


def position_limit(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "position_limit"
    if not _increases_exposure(i, a):
        return _ok(n, "reduces the position")
    price = order_price(i, c)
    if price is None:
        return _no(n, "no price to value the position")
    value = abs(_post_qty(i, a)) * price
    cap = p.max_position_pct * a.equity
    if value > cap:
        return _no(n, f"position after the order {value} > {p.max_position_pct:%} of equity ({cap})")
    return _ok(n, f"position after the order {value}")


def sector_exposure(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "sector_exposure"
    if not (isinstance(i.sector, str) and i.sector):
        return _no(n, "unknown sector")
    if not _increases_exposure(i, a):
        return _ok(n, "reduces exposure")
    price = order_price(i, c)
    if price is None:
        return _no(n, "no price to value the exposure")
    others = sum(
        (abs(pos.qty) * pos.price for sym, pos in a.positions.items() if pos.sector == i.sector and sym != i.symbol),
        Decimal(0),
    )
    exposure = others + abs(_post_qty(i, a)) * price
    cap = p.max_sector_pct * a.equity
    if exposure > cap:
        return _no(n, f"{i.sector} exposure after the order {exposure} > {cap}")
    return _ok(n, f"{i.sector} exposure after the order {exposure}")


def cooldown(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "cooldown"
    last = a.last_fill_at.get(i.symbol)
    if last is not None:
        since = (c.now - last).total_seconds()
        if since < p.cooldown_seconds:
            return _no(n, f"last {i.symbol} fill {since:.0f} s ago, cooldown {p.cooldown_seconds} s")
    return _ok(n)


def earnings_blackout(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """Single stocks only. A stock the earnings calendar doesn't cover is blocked, not waved through.
    Dates are compared in New York time: at 11 PM ET it is still 'today' for US earnings."""
    n = "earnings_blackout"
    if i.asset_class != "equity":
        return _ok(n, f"not applicable to {i.asset_class}")
    if i.symbol not in c.earnings_dates:
        return _no(n, f"{i.symbol} is not covered by the earnings calendar")
    today = c.now.astimezone(ET).date()
    for d in c.earnings_dates[i.symbol]:
        if abs((d - today).days) <= p.earnings_blackout_days:
            return _no(n, f"{i.symbol} earnings on {d}, within {p.earnings_blackout_days} days of {today}")
    return _ok(n)


def no_shorting(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "no_shorting"
    if p.allow_short:
        return _ok(n, "short selling allowed by policy")
    post = _post_qty(i, a)
    if post < 0:
        return _no(n, f"would leave a short position of {post}")
    return _ok(n)


def approval_required(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    n = "approval_required"
    if not p.require_approval:
        return _ok(n, "per-trade approval not required by policy")
    if i.intent_id in c.approved_intents:
        return _ok(n, "approval verified")
    return _no(n, "per-trade approval required and not verified")


def session_rules(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """23/5 rules: limit-only outside regular hours in extended mode, no options overnight, and a calendar
    that refuses dates it does not cover."""
    n = "session_rules"
    r = session.route(i, p, c.now)
    return Decision(n, r.ok, r.reason)


def quote_quality(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> Decision:
    """R5/R6: no trading on a stale, crossed or very wide quote, and no limit price far through the market."""
    n = "quote_quality"
    q = c.quotes.get(i.symbol)
    if q is None:
        return _no(n, f"no quote for {i.symbol}")
    if not (_pos_dec(q.bid) and _pos_dec(q.ask) and q.ask >= q.bid and _aware(q.ts)):
        return _no(n, f"unusable quote bid={q.bid!r} ask={q.ask!r}")
    age = (c.now - q.ts).total_seconds()
    if age > p.max_quote_age_seconds:
        return _no(n, f"quote is {age:.1f} s old, max {p.max_quote_age_seconds} s")
    if age < -FUTURE_SKEW.total_seconds():
        return _no(n, "quote timestamp is in the future")
    r = session.route(i, p, c.now)
    if r.send_at is not None:
        return _ok(n, f"queued for {r.send_at:%Y-%m-%d %H:%M} ET; today's spread is not the open's spread")
    if q.spread_bps > p.max_spread_bps:
        return _no(n, f"spread {q.spread_bps:.0f} bps > max {p.max_spread_bps} bps (bid {q.bid}, ask {q.ask})")
    away = p.max_limit_away_bps / 10_000
    if i.limit_price is not None:
        if i.side == "buy" and i.limit_price > q.ask * (1 + away):
            return _no(n, f"buy limit {i.limit_price} is more than {p.max_limit_away_bps} bps above the ask {q.ask}")
        if i.side == "sell" and i.limit_price < q.bid * (1 - away):
            return _no(n, f"sell limit {i.limit_price} is more than {p.max_limit_away_bps} bps below the bid {q.bid}")
    return _ok(n, f"quote {age:.1f} s old, spread {q.spread_bps:.1f} bps")


# Order matters only for readability of receipts: shape first, then data freshness, then limits.
REGISTRY: list[tuple[str, Guard]] = [
    ("well_formed", well_formed),
    ("signal_fresh", signal_fresh),
    ("max_order_notional", max_order_notional),
    ("daily_loss_limit", daily_loss_limit),
    ("account_stop", account_stop),
    ("allowed_assets", allowed_assets),
    ("position_limit", position_limit),
    ("sector_exposure", sector_exposure),
    ("cooldown", cooldown),
    ("earnings_blackout", earnings_blackout),
    ("no_shorting", no_shorting),
    ("approval_required", approval_required),
    ("session_rules", session_rules),
    ("quote_quality", quote_quality),
]


def _error_decision(name: str, exc: BaseException) -> Decision:
    return Decision(name, False, f"guard raised {type(exc).__name__}: {exc}")


def evaluate(i: OrderIntent, a: AccountState, p: Policy, c: MarketContext) -> GateResult:
    """Run every guard, even after one says no, so the receipt shows every reason an order failed."""
    decisions = []
    registry = list(REGISTRY)
    for name, guard in registry:
        try:
            d = guard(i, a, p, c)
            if not isinstance(d, Decision) or not isinstance(d.ok, bool):
                d = Decision(name, False, f"guard returned {d!r}, not a Decision")
        except Exception as exc:  # noqa: BLE001 - any failure inside a guard means "no"
            d = _error_decision(name, exc)
        decisions.append(d)
    return GateResult(tuple(decisions), expected_guards=len(registry))
