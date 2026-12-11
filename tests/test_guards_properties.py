"""Property tests: thousands of generated orders and accounts.

1. The gate never raises, whatever garbage it is given. It returns a decision, and garbage is blocked.
2. Whenever the gate says yes, an independent re-check of the rules (written separately, below) agrees.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from orderproof import guards
from orderproof.models import AccountState, Position
from tests.factories import NOW, account, ctx, intent, policy

SYMBOLS = ["AAPL", "MSFT", "XOM", "TSLA", "BTC-USD"]
SECTOR = {"AAPL": "Technology", "MSFT": "Technology", "XOM": "Energy", "TSLA": "Consumer", "BTC-USD": "Crypto"}

money = st.decimals(min_value=D("-5"), max_value=D("5000"), places=2, allow_nan=False, allow_infinity=False)
qty = st.decimals(min_value=D("-2"), max_value=D("30"), places=3, allow_nan=False, allow_infinity=False)

VALID_TOKENS = {"AAPL", "MSFT", "XOM", "BTC-USD", "buy", "sell", "market", "limit", "stop", "stop_limit"}
junk = st.one_of(
    st.none(),
    st.integers(),
    st.floats(allow_nan=True),
    st.text(max_size=5).filter(lambda t: t not in VALID_TOKENS),
    st.just(D("NaN")),
)


MID = {"AAPL": D("200"), "MSFT": D("400"), "XOM": D("110"), "TSLA": D("250"), "BTC-USD": D("90000")}


@st.composite
def worlds(draw):
    """Mostly near-valid worlds, so a real share of orders is allowed and the oracle has work to do.
    (A first version drew from very wide ranges: only 0.19% of orders were allowed, which made the
    oracle check close to vacuous. The test now also asserts a minimum allowed share; see below.)"""
    sym = draw(st.sampled_from(SYMBOLS))
    order_type = draw(st.sampled_from(["market", "limit", "stop", "stop_limit"]))
    price = (MID[sym] * draw(st.decimals(min_value=D("0.97"), max_value=D("1.03"), places=3))).quantize(D("0.01"))
    notional_target = draw(st.decimals(min_value=D("-50"), max_value=D("1200"), places=2))
    q = (notional_target / MID[sym]).quantize(D("0.0001"))
    i = intent(
        symbol=sym,
        asset_class="crypto" if sym == "BTC-USD" else "equity",
        sector=SECTOR[sym],
        side=draw(st.sampled_from(["buy", "sell"])),
        qty=q,
        order_type=order_type,
        limit_price=None if order_type in ("market", "stop") else price,
        stop_price=price if order_type in ("stop", "stop_limit") else None,
        signal_ts=NOW - timedelta(seconds=draw(st.integers(-3, 66))),
    )
    positions = {}
    for s in draw(st.lists(st.sampled_from(SYMBOLS), unique=True, max_size=4)):
        pos_value = draw(st.decimals(min_value=D("-500"), max_value=D("3500"), places=2))
        positions[s] = Position((pos_value / MID[s]).quantize(D("0.0001")), MID[s], SECTOR[s])
    equity = draw(st.decimals(min_value=D("4000"), max_value=D("20000"), places=2))
    a = account(
        equity=equity,
        start_of_day_equity=equity + draw(st.decimals(min_value=D("-500"), max_value=D("800"), places=2)),
        positions=positions,
        last_fill_at={sym: NOW - timedelta(seconds=draw(st.integers(0, 1000)))} if draw(st.booleans()) else {},
    )
    p = policy(allow_short=draw(st.booleans()), require_approval=draw(st.sampled_from([False, False, False, True])))
    c = ctx(approved_intents=frozenset({"i-1"}) if draw(st.booleans()) else frozenset())
    return i, a, p, c


def oracle_violations(i, a: AccountState, p, c) -> list[str]:
    """An independent, deliberately simple restatement of the rules. Not shared with guards.py."""
    v = []
    q = c.quotes.get(i.symbol)
    price = i.limit_price if i.limit_price is not None else (q.ask if i.side == "buy" else q.bid) if q else None
    if i.stop_price is not None and i.limit_price is None:
        price = i.stop_price
    if price is None or i.qty * price > p.max_order_notional:
        v.append("notional")
    if a.equity <= p.account_stop_equity:
        v.append("stop")
    if i.symbol not in p.allowed_symbols:
        v.append("symbol")
    cur = a.positions[i.symbol].qty if i.symbol in a.positions else D(0)
    post = cur + i.qty if i.side == "buy" else cur - i.qty
    if post < 0 and not p.allow_short:
        v.append("short")
    if a.equity > 0 and abs(post) > abs(cur) and abs(post) * price > p.max_position_pct * a.equity:
        v.append("position")
    if p.require_approval and i.intent_id not in c.approved_intents:
        v.append("approval")
    if i.qty <= 0:
        v.append("qty")
    if q is None or q.spread_bps > p.max_spread_bps:
        v.append("spread")
    if i.limit_price is not None and q is not None:
        if i.side == "buy" and i.limit_price > q.ask * (1 + p.max_limit_away_bps / 10_000):
            v.append("fat_finger_buy")
        if i.side == "sell" and i.limit_price < q.bid * (1 - p.max_limit_away_bps / 10_000):
            v.append("fat_finger_sell")
    return v


@settings(max_examples=3000, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(worlds())
def test_whenever_the_gate_allows_the_oracle_finds_no_violation(world):
    _COUNTS[0] += 1
    i, a, p, c = world
    allowed = guards.evaluate(i, a, p, c).allowed
    event("allowed" if allowed else "blocked")  # shown by --hypothesis-show-statistics
    if allowed:
        _COUNTS[1] += 1
        assert oracle_violations(i, a, p, c) == []


_COUNTS = [0, 0]  # [worlds generated, worlds allowed]


def test_the_oracle_property_was_not_vacuous():
    """Runs after the property test (pytest keeps file order). At least 5% of generated orders must have
    been allowed, otherwise 'the oracle agreed every time' says nothing."""
    total, allowed = _COUNTS
    if total == 0:
        import pytest

        pytest.skip("property test not run in this session")
    assert allowed / total >= 0.05, f"only {allowed} of {total} generated orders were allowed"


@settings(max_examples=1500, deadline=None)
@given(
    field=st.sampled_from(["qty", "limit_price", "side", "symbol", "signal_ts", "order_type"]),
    value=junk,
)
def test_garbage_never_raises_and_is_never_allowed(field, value):
    i = replace(intent(), **{field: value})
    result = guards.evaluate(i, account(), policy(), ctx())
    assert not result.allowed, (field, value, result.decisions)


@settings(max_examples=500, deadline=None)
@given(junk_equity=junk)
def test_garbage_account_never_raises_and_is_blocked(junk_equity):
    result = guards.evaluate(intent(), account(equity=junk_equity), policy(), ctx())
    assert not result.allowed
