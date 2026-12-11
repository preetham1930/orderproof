"""Plain data. Money and quantities are Decimal everywhere: a float price is how 0.1 + 0.2 bugs reach a broker."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

SIDES = frozenset({"buy", "sell"})
ORDER_TYPES = frozenset({"market", "limit", "stop", "stop_limit"})
ASSET_CLASSES = frozenset({"equity", "etf", "option", "future", "crypto", "prediction"})


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    ts: datetime  # when the quote was observed at the source (tz-aware)

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> Decimal:
        """Spread as basis points of the mid (1% = 100 bps)."""
        return (self.ask - self.bid) / self.mid * 10_000


@dataclass(frozen=True)
class OrderIntent:
    """What an agent (or a human) wants to send. Nothing here is trusted until the gate says so."""

    intent_id: str
    account_id: str
    symbol: str
    asset_class: str
    side: str
    qty: Decimal
    order_type: str
    signal_ts: datetime  # when the data that triggered this order was published (tz-aware)
    sector: str | None = None
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None


@dataclass(frozen=True)
class Position:
    qty: Decimal  # signed: negative is short
    price: Decimal  # last mark
    sector: str


@dataclass(frozen=True)
class AccountState:
    account_id: str
    equity: Decimal
    start_of_day_equity: Decimal
    positions: Mapping[str, Position] = field(default_factory=dict)
    last_fill_at: Mapping[str, datetime] = field(default_factory=dict)  # per symbol
    # When the positions were read from the broker. `positions` holds filled quantities only: an order still open
    # at the broker, or filled after this time, is not in it, so the gate adds it (gate.with_in_flight).
    # None = assume no fill is included (the conservative choice).
    as_of: datetime | None = None


@dataclass(frozen=True)
class Policy:
    """The user's guardrails. Every limit is explicit; there are no 'unlimited' defaults."""

    max_order_notional: Decimal  # USD per order
    daily_loss_limit: Decimal  # USD drop from start-of-day equity that stops new risk
    account_stop_equity: Decimal  # equity at or below this halts the account
    allowed_symbols: frozenset[str]
    allowed_asset_classes: frozenset[str]
    max_position_pct: Decimal  # post-trade |position| / equity, e.g. Decimal("0.20")
    max_sector_pct: Decimal  # post-trade |sector exposure| / equity
    cooldown_seconds: int  # minimum time since the last fill in the same symbol
    earnings_blackout_days: int  # calendar days either side of an earnings date
    allow_short: bool
    require_approval: bool
    max_signal_age_seconds: int  # R5: decisions on stale data are blocked
    session_mode: str = "queue_for_open"  # or "extended" (see session.py)
    max_quote_age_seconds: int = 5
    max_spread_bps: Decimal = Decimal("50")  # 0.5%; Conviction's overnight AAPL example was ~182 bps
    max_limit_away_bps: Decimal = Decimal("100")  # a buy limit > 1% above the ask is treated as a fat finger


@dataclass(frozen=True)
class MarketContext:
    """Everything the gate may look at besides the order, the account and the policy."""

    now: datetime  # tz-aware
    quotes: Mapping[str, Quote] = field(default_factory=dict)
    # Symbols present here are covered by the earnings calendar; the tuple may be empty.
    earnings_dates: Mapping[str, tuple[date, ...]] = field(default_factory=dict)
    approved_intents: frozenset[str] = frozenset()  # intent_ids whose approval was verified (M6)
    # intent_ids being released at the open after waiting in the queue. Their signal was checked for freshness
    # when they were queued; every other guard runs again on the account and market as they are now.
    released_intents: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Decision:
    guard: str
    ok: bool
    reason: str


@dataclass(frozen=True)
class GateResult:
    decisions: tuple[Decision, ...]
    expected_guards: int

    @property
    def allowed(self) -> bool:
        # "No guard said no" is not enough: every registered guard must have run and said yes.
        return len(self.decisions) == self.expected_guards > 0 and all(d.ok for d in self.decisions)

    @property
    def blocked_by(self) -> list[str]:
        return [d.guard for d in self.decisions if not d.ok]
