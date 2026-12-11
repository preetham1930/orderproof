"""One guard at a time: the baseline passes, one change trips exactly the guard under test.

Boundaries are tested on both sides, because `>` vs `>=` is where limits quietly go wrong.
"""

from datetime import UTC, date, timedelta
from decimal import Decimal as D

import pytest

from orderproof import guards
from orderproof.models import Position
from tests.factories import NOW, account, ctx, intent, policy


def check(guard, i=None, a=None, p=None, c=None):
    return guard(i or intent(), a or account(), p or policy(), c or ctx())


# --- the baseline ------------------------------------------------------------------------------

def test_baseline_order_passes_every_guard():
    result = guards.evaluate(intent(), account(), policy(), ctx())
    assert result.allowed, result.blocked_by
    assert len(result.decisions) == len(guards.REGISTRY)


# --- well_formed (R1: wrong symbol, side, quantity or price) -------------------------------------

@pytest.mark.parametrize(
    "change",
    [
        {"qty": D("0")},
        {"qty": D("-1")},
        {"qty": 2.0},  # a float, not a Decimal
        {"qty": D("NaN")},
        {"side": "BUY"},
        {"side": "hold"},
        {"symbol": "aapl"},
        {"symbol": "AAPL; DROP"},
        {"symbol": ""},
        {"order_type": "limit", "limit_price": None},
        {"order_type": "limit", "limit_price": D("0")},
        {"order_type": "market", "limit_price": D("200")},
        {"order_type": "stop", "limit_price": None, "stop_price": None},
        {"order_type": "teleport"},
        {"asset_class": "beanie-babies"},
    ],
)
def test_well_formed_rejects(change):
    assert not check(guards.well_formed, i=intent(**change)).ok


def test_well_formed_accepts_market_order_without_price():
    assert check(guards.well_formed, i=intent(order_type="market", limit_price=None)).ok


# --- signal_fresh (R5: stale or impossible timestamps) -------------------------------------------

def test_signal_exactly_at_max_age_passes():
    assert check(guards.signal_fresh, i=intent(signal_ts=NOW - timedelta(seconds=60))).ok


def test_signal_older_than_max_age_is_blocked():
    assert not check(guards.signal_fresh, i=intent(signal_ts=NOW - timedelta(seconds=61))).ok


def test_signal_from_the_future_is_blocked():
    assert not check(guards.signal_fresh, i=intent(signal_ts=NOW + timedelta(seconds=5))).ok


# --- max_order_notional ------------------------------------------------------------------------

def test_notional_equal_to_limit_passes():
    assert check(guards.max_order_notional, i=intent(qty=D("5"))).ok  # 5 x 200 = 1000


def test_notional_one_cent_over_is_blocked():
    assert not check(guards.max_order_notional, i=intent(qty=D("5"), limit_price=D("200.002"))).ok


def test_market_order_priced_at_the_ask():
    # 5 x 200.02 = 1000.10 > 1000: a market buy is priced at the ask, not at a hopeful mid.
    assert not check(guards.max_order_notional, i=intent(qty=D("5"), order_type="market", limit_price=None)).ok


def test_market_order_without_a_quote_is_blocked():
    c = ctx(quotes={})
    assert not check(guards.max_order_notional, i=intent(order_type="market", limit_price=None), c=c).ok


# --- daily_loss_limit --------------------------------------------------------------------------

def test_daily_loss_reached_blocks_new_risk():
    assert not check(guards.daily_loss_limit, a=account(equity=D("9500"))).ok


def test_daily_loss_just_under_limit_passes():
    assert check(guards.daily_loss_limit, a=account(equity=D("9500.01"))).ok


def test_daily_loss_reached_still_allows_reducing_a_position():
    i = intent(symbol="MSFT", side="sell", qty=D("1"), limit_price=D("400"))
    assert check(guards.daily_loss_limit, i=i, a=account(equity=D("9000"))).ok


def test_daily_loss_reached_blocks_flipping_long_to_short():
    """Long 3 MSFT, sell 5: the result is a new short of 2, not a smaller position (found in a review)."""
    i = intent(symbol="MSFT", side="sell", qty=D("5"), limit_price=D("400"))
    assert not check(guards.daily_loss_limit, i=i, a=account(equity=D("9000")), p=policy(allow_short=True)).ok


# --- account_stop ------------------------------------------------------------------------------

def test_account_stop_halts_everything_even_sells():
    i = intent(symbol="MSFT", side="sell", qty=D("1"), limit_price=D("400"))
    assert not check(guards.account_stop, i=i, a=account(equity=D("5000"))).ok


def test_account_above_stop_passes():
    assert check(guards.account_stop, a=account(equity=D("5000.01"))).ok


# --- allowed_assets ----------------------------------------------------------------------------

def test_symbol_not_on_the_list_is_blocked():
    assert not check(guards.allowed_assets, i=intent(symbol="TSLA")).ok


def test_asset_class_not_allowed_is_blocked():
    assert not check(guards.allowed_assets, i=intent(asset_class="option")).ok


# --- position_limit ----------------------------------------------------------------------------

def test_position_at_limit_passes():
    i = intent(qty=D("10"))  # 10 x 200 = 2000 = 20% of 10,000
    assert check(guards.position_limit, i=i).ok


def test_position_over_limit_is_blocked():
    assert not check(guards.position_limit, i=intent(qty=D("10.01"))).ok


def test_reducing_an_oversized_position_is_allowed():
    a = account(positions={"AAPL": Position(D("15"), D("200"), "Technology")})  # 30%, already over
    i = intent(side="sell", qty=D("1"))
    assert check(guards.position_limit, i=i, a=a).ok


# --- sector_exposure ---------------------------------------------------------------------------

def test_sector_at_limit_passes():
    i = intent(qty=D("9"))  # MSFT 1,200 + AAPL 1,800 = 3,000 = 30%
    assert check(guards.sector_exposure, i=i).ok


def test_sector_over_limit_is_blocked():
    assert not check(guards.sector_exposure, i=intent(qty=D("9.01"))).ok


def test_unknown_sector_is_blocked():
    assert not check(guards.sector_exposure, i=intent(sector=None)).ok


# --- cooldown ----------------------------------------------------------------------------------

def test_cooldown_not_over_is_blocked():
    a = account(last_fill_at={"AAPL": NOW - timedelta(seconds=299)})
    assert not check(guards.cooldown, a=a).ok


def test_cooldown_over_passes():
    a = account(last_fill_at={"AAPL": NOW - timedelta(seconds=300)})
    assert check(guards.cooldown, a=a).ok


# --- earnings_blackout -------------------------------------------------------------------------

def test_inside_earnings_blackout_is_blocked():
    c = ctx(earnings_dates={"AAPL": (NOW.date() + timedelta(days=2),)})
    assert not check(guards.earnings_blackout, c=c).ok


def test_day_after_earnings_inside_window_is_blocked():
    c = ctx(earnings_dates={"AAPL": (NOW.date() - timedelta(days=1),)})
    assert not check(guards.earnings_blackout, c=c).ok


def test_outside_earnings_blackout_passes():
    c = ctx(earnings_dates={"AAPL": (NOW.date() + timedelta(days=3),)})
    assert check(guards.earnings_blackout, c=c).ok


def test_equity_missing_from_earnings_calendar_is_blocked():
    assert not check(guards.earnings_blackout, c=ctx(earnings_dates={})).ok


def test_crypto_has_no_earnings_and_passes():
    i = intent(symbol="BTC-USD", asset_class="crypto", sector="Crypto", qty=D("0.001"), limit_price=D("90000"))
    assert check(guards.earnings_blackout, i=i, c=ctx(earnings_dates={})).ok


def test_earnings_dates_are_compared_in_new_york_time():
    # 11 PM ET on 10 Dec is already 11 Dec in UTC. With a 0-day window and earnings on 11 Dec,
    # the order is NOT in blackout in New York, though a UTC comparison would say it is.
    from datetime import datetime
    late = datetime(2026, 12, 11, 4, 0, tzinfo=UTC)  # = 10 Dec 11:00 PM ET
    c = ctx(now=late, earnings_dates={"AAPL": (date(2026, 12, 11),)})
    assert check(guards.earnings_blackout, p=policy(earnings_blackout_days=0), c=c).ok


# --- no_shorting -------------------------------------------------------------------------------

def test_selling_what_you_do_not_own_is_blocked():
    assert not check(guards.no_shorting, i=intent(side="sell")).ok


def test_selling_down_to_zero_passes():
    i = intent(symbol="MSFT", side="sell", qty=D("3"), limit_price=D("400"))
    assert check(guards.no_shorting, i=i).ok


def test_selling_past_zero_is_blocked():
    i = intent(symbol="MSFT", side="sell", qty=D("3.0001"), limit_price=D("400"))
    assert not check(guards.no_shorting, i=i).ok


def test_short_allowed_when_policy_says_so():
    assert check(guards.no_shorting, i=intent(side="sell"), p=policy(allow_short=True)).ok


# --- approval_required -------------------------------------------------------------------------

def test_unapproved_order_is_blocked_when_approval_required():
    assert not check(guards.approval_required, p=policy(require_approval=True)).ok


def test_approved_order_passes():
    c = ctx(approved_intents=frozenset({"i-1"}))
    assert check(guards.approval_required, p=policy(require_approval=True), c=c).ok


# --- the gate itself fails closed -----------------------------------------------------------------

def test_a_guard_that_raises_blocks_the_order(monkeypatch):
    def boom(*_):
        raise ZeroDivisionError("bad data")

    monkeypatch.setattr(guards, "REGISTRY", [("boom", boom), *guards.REGISTRY])
    result = guards.evaluate(intent(), account(), policy(), ctx())
    assert not result.allowed
    assert result.blocked_by == ["boom"]
    assert "ZeroDivisionError" in result.decisions[0].reason


def test_no_guards_means_no_order(monkeypatch):
    monkeypatch.setattr(guards, "REGISTRY", [])
    assert not guards.evaluate(intent(), account(), policy(), ctx()).allowed


def test_zero_equity_blocks_rather_than_dividing_by_zero():
    result = guards.evaluate(intent(), account(equity=D("0"), start_of_day_equity=D("0")), policy(), ctx())
    assert not result.allowed
