"""US equity sessions for the 23/5 week, and where an order should go given the time and the user's policy.

Rules (sources in data/us_equity_calendar.json):
- Overnight 21:00-04:00 ET, Sunday night to Thursday night; pre-market 04:00-09:30; regular 09:30-16:00;
  after-hours 16:00-20:00; pause 20:00-21:00. Closed Friday 20:00 to Sunday 21:00.
- The trading date rolls at 21:00: a trade at 10 PM Monday belongs to Tuesday.
- An overnight session exists only if the trading date it belongs to is a trading day. That one rule gives
  NYSE's holiday notes: no session the evening before a holiday; it resumes the evening of the holiday.
- Early-close days: regular ends 13:00, after-hours ends 17:00.
- Overnight: limit orders only (no market, no stop); options don't trade outside regular hours.

Two policy modes:
- queue_for_open: what Conviction's page describes today. Outside regular hours the order is queued and
  sent at the next regular open.
- extended: trade in whatever session is open now (limit orders only outside regular hours); in the pause
  or at the weekend, queue for the next session start.
Anything the calendar does not cover raises OutsideCalendar, which the guards turn into a block.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from importlib import resources
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
PRE_OPEN, REG_OPEN, REG_CLOSE, LATE_CLOSE, OVERNIGHT_OPEN = time(4), time(9, 30), time(16), time(20), time(21)

_CAL = json.loads(resources.files("orderproof.data").joinpath("us_equity_calendar.json").read_text("utf-8"))
HOLIDAYS = {date.fromisoformat(d) for d in _CAL["holidays"]}
EARLY_CLOSES = {
    date.fromisoformat(d): (time.fromisoformat(v["core_close"]), time.fromisoformat(v["late_close"]))
    for d, v in _CAL["early_closes"].items()
}
COVER_START, COVER_END = (date.fromisoformat(d) for d in _CAL["covers"])


class OutsideCalendar(Exception):
    pass


@dataclass(frozen=True)
class SessionInfo:
    session: str  # overnight | pre | regular | after | closed
    trading_date: date | None


@dataclass(frozen=True)
class Routing:
    ok: bool
    session: str  # the session the order will trade in
    send_at: datetime | None  # None = send now
    reason: str


def is_trading_day(d: date) -> bool:
    if not COVER_START <= d <= COVER_END:
        raise OutsideCalendar(f"{d} is outside the modelled calendar {COVER_START}..{COVER_END}")
    return d.weekday() < 5 and d not in HOLIDAYS


def _et(t: datetime) -> datetime:
    if t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("naive datetime: the session depends on the time zone")
    return t.astimezone(ET)


def classify(t: datetime) -> SessionInfo:
    x = _et(t)
    d, tod = x.date(), x.time()
    if tod >= OVERNIGHT_OPEN:
        nd = d + timedelta(days=1)
        return SessionInfo("overnight", nd) if is_trading_day(nd) else SessionInfo("closed", None)
    if tod < PRE_OPEN:
        return SessionInfo("overnight", d) if is_trading_day(d) else SessionInfo("closed", None)
    if not is_trading_day(d):
        return SessionInfo("closed", None)
    core_close, late_close = EARLY_CLOSES.get(d, (REG_CLOSE, LATE_CLOSE))
    if tod < REG_OPEN:
        return SessionInfo("pre", d)
    if tod < core_close:
        return SessionInfo("regular", d)
    if tod < late_close:
        return SessionInfo("after", d)
    return SessionInfo("closed", None)  # the evening pause (20:00-21:00, or 17:00-21:00 on early-close days)


def next_regular_open(t: datetime) -> datetime:
    """The regular-session open at or after t (t itself if the regular session is open now)."""
    x = _et(t)
    if classify(x).session == "regular":
        return x
    d = x.date()
    if x.time() >= REG_OPEN:
        d += timedelta(days=1)
    for _ in range(15):
        if is_trading_day(d):
            return datetime.combine(d, REG_OPEN, tzinfo=ET)
        d += timedelta(days=1)
    raise OutsideCalendar("no regular open within 15 days")


def next_session_start(t: datetime) -> datetime:
    """The first moment after t at which any session (overnight or pre-market) is open."""
    x = _et(t)
    d = x.date()
    for _ in range(15):
        for hhmm in (PRE_OPEN, OVERNIGHT_OPEN):
            cand = datetime.combine(d, hhmm, tzinfo=ET)
            if cand > x and classify(cand).session != "closed":
                return cand
        d += timedelta(days=1)
    raise OutsideCalendar("no session within 15 days")


def _extended_rules(asset_class: str, order_type: str, sess: str) -> str | None:
    """Returns a reason to block, or None."""
    if sess == "regular":
        return None
    if asset_class == "option":
        return f"options do not trade in the {sess} session"
    if order_type != "limit":
        return f"only limit orders are accepted in the {sess} session, not {order_type}"
    return None


def route(i, policy, now: datetime) -> Routing:
    if i.asset_class == "crypto":
        return Routing(True, "24x7", None, "crypto trades around the clock")
    if i.asset_class not in ("equity", "etf", "option"):
        return Routing(False, "unknown", None, f"no session calendar modelled for {i.asset_class}")
    info = classify(now)
    mode = getattr(policy, "session_mode", None)
    if mode == "queue_for_open":
        if info.session == "regular":
            return Routing(True, "regular", None, "regular session open")
        at = next_regular_open(now)
        why = f"{info.session} now: queued for the next regular open {at:%Y-%m-%d %H:%M} ET"
        return Routing(True, "regular", at, why)
    if mode == "extended":
        if info.session != "closed":
            why = _extended_rules(i.asset_class, i.order_type, info.session)
            return Routing(why is None, info.session, None, why or f"{info.session} session open")
        at = next_session_start(now)
        sess = classify(at).session
        why = _extended_rules(i.asset_class, i.order_type, sess)
        return Routing(why is None, sess, at, why or f"market closed: queued for the {sess} session at {at:%H:%M} ET")
    return Routing(False, "unknown", None, f"unknown session_mode {mode!r}")
