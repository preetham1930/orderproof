"""A baseline world in which one order passes every guard. Each test changes one thing and checks one guard."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from orderproof.models import AccountState, MarketContext, OrderIntent, Policy, Position, Quote

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=ET)  # Thursday 3:00 PM ET, regular session


def policy(**kw) -> Policy:
    base = Policy(
        max_order_notional=D("1000"),
        daily_loss_limit=D("500"),
        account_stop_equity=D("5000"),
        allowed_symbols=frozenset({"AAPL", "MSFT", "XOM", "BTC-USD"}),
        allowed_asset_classes=frozenset({"equity", "crypto"}),
        max_position_pct=D("0.20"),
        max_sector_pct=D("0.30"),
        cooldown_seconds=300,
        earnings_blackout_days=2,
        allow_short=False,
        require_approval=False,
        max_signal_age_seconds=60,
    )
    return replace(base, **kw)


def account(**kw) -> AccountState:
    base = AccountState(
        account_id="acct-1",
        equity=D("10000"),
        start_of_day_equity=D("10000"),
        positions={"MSFT": Position(qty=D("3"), price=D("400"), sector="Technology")},  # $1,200 = 12%
        last_fill_at={},
    )
    return replace(base, **kw)


def quotes() -> dict[str, Quote]:
    ts = NOW - timedelta(seconds=1)
    return {
        "AAPL": Quote("AAPL", D("199.98"), D("200.02"), ts),
        "MSFT": Quote("MSFT", D("399.90"), D("400.10"), ts),
        "XOM": Quote("XOM", D("109.95"), D("110.05"), ts),
        "BTC-USD": Quote("BTC-USD", D("90000"), D("90010"), ts),
    }


def ctx(**kw) -> MarketContext:
    base = MarketContext(
        now=NOW,
        quotes=quotes(),
        earnings_dates={
            "AAPL": (date(2027, 1, 28),),
            "MSFT": (date(2027, 1, 27),),
            "XOM": (date(2027, 1, 30),),
        },
    )
    return replace(base, **kw)


def intent(**kw) -> OrderIntent:
    base = OrderIntent(
        intent_id="i-1",
        account_id="acct-1",
        symbol="AAPL",
        asset_class="equity",
        side="buy",
        qty=D("2"),
        order_type="limit",
        limit_price=D("200.00"),  # $400 notional
        sector="Technology",
        signal_ts=NOW - timedelta(seconds=5),
    )
    return replace(base, **kw)
