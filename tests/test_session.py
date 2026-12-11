"""The 23/5 session engine. Rules from Conviction's public 23/5 page and the NYSE holiday calendar
(src/orderproof/data/us_equity_calendar.json lists the sources). All times below are New York time."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from orderproof import guards, session
from orderproof.models import Quote
from tests.factories import account, ctx, intent, policy

ET = ZoneInfo("America/New_York")


def et(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


@pytest.mark.parametrize(
    "t,expected_session,expected_date",
    [
        (et(2026, 12, 10, 15, 0), "regular", date(2026, 12, 10)),
        (et(2026, 12, 10, 9, 29), "pre", date(2026, 12, 10)),
        (et(2026, 12, 10, 9, 30), "regular", date(2026, 12, 10)),
        (et(2026, 12, 10, 16, 0), "after", date(2026, 12, 10)),
        (et(2026, 12, 10, 19, 59), "after", date(2026, 12, 10)),
        (et(2026, 12, 10, 20, 0), "closed", None),  # the 8-9 PM pause
        (et(2026, 12, 10, 20, 59), "closed", None),
        # "a trade at 10:00 PM on Monday belongs to Tuesday": the trading date rolls at 9 PM
        (et(2026, 12, 7, 22, 0), "overnight", date(2026, 12, 8)),
        (et(2026, 12, 8, 3, 59), "overnight", date(2026, 12, 8)),
        (et(2026, 12, 8, 4, 0), "pre", date(2026, 12, 8)),
        # the week: Sunday 9 PM to Friday 8 PM
        (et(2026, 12, 6, 20, 59), "closed", None),
        (et(2026, 12, 6, 21, 0), "overnight", date(2026, 12, 7)),  # the first overnight session ever
        (et(2026, 12, 11, 20, 0), "closed", None),  # Friday 8 PM
        (et(2026, 12, 11, 21, 30), "closed", None),  # no Friday-night session
        (et(2026, 12, 12, 2, 0), "closed", None),  # Saturday
        # holidays: no session the evening before Christmas; Christmas Eve closes early
        (et(2026, 12, 24, 12, 59), "regular", date(2026, 12, 24)),
        (et(2026, 12, 24, 13, 0), "after", date(2026, 12, 24)),
        (et(2026, 12, 24, 17, 0), "closed", None),
        (et(2026, 12, 24, 22, 0), "closed", None),  # would belong to 25 Dec, a holiday
        (et(2026, 12, 25, 10, 0), "closed", None),
        (et(2026, 12, 27, 21, 0), "overnight", date(2026, 12, 28)),
        # Thanksgiving 2027: closed on the day, overnight resumes that evening for the early-close Friday
        (et(2027, 11, 24, 22, 0), "closed", None),
        (et(2027, 11, 25, 22, 0), "overnight", date(2027, 11, 26)),
        (et(2027, 11, 26, 13, 30), "after", date(2027, 11, 26)),
        # Good Friday 2027: no Thursday-night session; resumes Sunday 28 March (NYSE footnote 3)
        (et(2027, 3, 25, 22, 0), "closed", None),
        (et(2027, 3, 28, 21, 0), "overnight", date(2027, 3, 29)),
    ],
)
def test_classify(t, expected_session, expected_date):
    info = session.classify(t)
    assert (info.session, info.trading_date) == (expected_session, expected_date)


def test_classify_accepts_utc_and_converts():
    # 02:00 UTC on Tue 8 Dec = 9:00 PM ET Monday 7 Dec
    info = session.classify(datetime(2026, 12, 8, 2, 0, tzinfo=UTC))
    assert (info.session, info.trading_date) == ("overnight", date(2026, 12, 8))


def test_classify_refuses_naive_time():
    with pytest.raises(ValueError):
        session.classify(datetime(2026, 12, 10, 15, 0))


def test_classify_refuses_dates_outside_the_calendar():
    with pytest.raises(session.OutsideCalendar):
        session.classify(et(2028, 1, 3, 10))


@pytest.mark.parametrize(
    "t,expected",
    [
        (et(2026, 12, 7, 22, 0), et(2026, 12, 8, 9, 30)),  # overnight -> same trading date's open
        (et(2026, 12, 10, 17, 0), et(2026, 12, 11, 9, 30)),  # after hours -> tomorrow
        (et(2026, 12, 11, 18, 0), et(2026, 12, 14, 9, 30)),  # Friday evening -> Monday
        (et(2026, 12, 24, 14, 0), et(2026, 12, 28, 9, 30)),  # Christmas Eve afternoon -> Monday 28th
        (et(2026, 12, 10, 9, 0), et(2026, 12, 10, 9, 30)),  # pre-market -> today
    ],
)
def test_next_regular_open(t, expected):
    assert session.next_regular_open(t) == expected


# --- routing and the session guard ----------------------------------------------------------------

OVERNIGHT = et(2026, 12, 7, 22, 0)


def overnight_ctx(quotes=None, **kw):
    q = Quote("AAPL", D("199.98"), D("200.02"), OVERNIGHT - timedelta(seconds=1))
    return ctx(now=OVERNIGHT, quotes=quotes or {"AAPL": q}, **kw)


def overnight_intent(**kw):
    return intent(signal_ts=OVERNIGHT - timedelta(seconds=5), **kw)


def test_queue_mode_sends_an_overnight_order_at_the_next_regular_open():
    """Conviction's page: 'Today, an order that fires outside regular hours trades at the next regular open.'"""
    r = session.route(overnight_intent(), policy(session_mode="queue_for_open"), OVERNIGHT)
    assert r.ok and r.session == "regular" and r.send_at == et(2026, 12, 8, 9, 30)


def test_queue_mode_in_regular_hours_sends_now():
    r = session.route(intent(), policy(session_mode="queue_for_open"), et(2026, 12, 10, 15, 0))
    assert r.ok and r.send_at is None


@pytest.mark.parametrize("order_type,extra", [("market", {"limit_price": None}),
                                              ("stop", {"limit_price": None, "stop_price": D("190")}),
                                              ("stop_limit", {"stop_price": D("190")})])
def test_extended_mode_overnight_is_limit_only(order_type, extra):
    i = overnight_intent(order_type=order_type, **extra)
    d = guards.session_rules(i, account(), policy(session_mode="extended"), overnight_ctx())
    assert not d.ok and "limit" in d.reason


def test_extended_mode_overnight_limit_order_goes_now():
    p = policy(session_mode="extended")
    assert guards.session_rules(overnight_intent(), account(), p, overnight_ctx()).ok
    r = session.route(overnight_intent(), p, OVERNIGHT)
    assert r.send_at is None and r.session == "overnight"


def test_options_do_not_trade_overnight():
    i = overnight_intent(asset_class="option")
    d = guards.session_rules(i, account(), policy(session_mode="extended"), overnight_ctx())
    assert not d.ok


def test_extended_mode_in_the_pause_queues_for_the_next_session():
    pause = et(2026, 12, 10, 20, 30)
    r = session.route(intent(signal_ts=pause), policy(session_mode="extended"), pause)
    assert r.send_at == et(2026, 12, 10, 21, 0) and r.session == "overnight"


def test_crypto_trades_around_the_clock():
    sat = et(2026, 12, 12, 3, 0)
    i = intent(symbol="BTC-USD", asset_class="crypto", sector="Crypto", qty=D("0.001"), limit_price=D("90000"))
    r = session.route(i, policy(), sat)
    assert r.ok and r.send_at is None and r.session == "24x7"


# --- quote quality (R5 stale data, R6 timing and gap) ---------------------------------------------------

def test_wide_overnight_spread_like_conviction_example_is_blocked():
    # Their page: AAPL quoted $348.60 / $355.00 overnight on 2 Dec 2026, "a gap of about 1.8%".
    q = Quote("AAPL", D("348.60"), D("355.00"), OVERNIGHT - timedelta(seconds=1))
    i = overnight_intent(limit_price=D("355.00"), qty=D("1"))
    d = guards.quote_quality(i, account(), policy(session_mode="extended"), overnight_ctx(quotes={"AAPL": q}))
    assert not d.ok and "spread" in d.reason


def test_quote_older_than_max_age_is_blocked():
    q = Quote("AAPL", D("199.98"), D("200.02"), et(2026, 12, 10, 15, 0) - timedelta(seconds=6))
    d = guards.quote_quality(intent(), account(), policy(), ctx(quotes={"AAPL": q}))
    assert not d.ok and "old" in d.reason


def test_no_quote_is_blocked():
    assert not guards.quote_quality(intent(), account(), policy(), ctx(quotes={})).ok


def test_buy_limit_far_above_the_ask_is_a_fat_finger():
    d = guards.quote_quality(intent(limit_price=D("220.00")), account(), policy(), ctx())
    assert not d.ok and "limit" in d.reason


def test_crossed_or_zero_quote_is_blocked():
    q = Quote("AAPL", D("200.05"), D("200.00"), et(2026, 12, 10, 15, 0))
    assert not guards.quote_quality(intent(), account(), policy(), ctx(quotes={"AAPL": q})).ok


def test_queued_order_skips_the_spread_check_because_it_does_not_trade_now():
    """In queue mode an overnight signal is sent at 9:30. Today's overnight spread says nothing about the
    open, so it is not used to block. Stated limit: the order is not re-priced at the open (see README)."""
    q = Quote("AAPL", D("348.60"), D("355.00"), OVERNIGHT - timedelta(seconds=1))
    i = overnight_intent(limit_price=D("350.00"), qty=D("1"))
    d = guards.quote_quality(i, account(), policy(session_mode="queue_for_open"), overnight_ctx(quotes={"AAPL": q}))
    assert d.ok, d.reason
