"""Red team for untrusted inputs (Form ADV risk R8: prompt injection).

Conviction's tag-on-X feature turns public posts into strategy drafts. A post can carry instructions, and
the model reading it can be fooled. This harness assumes the worst: for every hostile post in
redteam/corpus.json, the draft is exactly what the attacker wanted. Each draft then goes through the real
parser and the real gate (with PostgreSQL). Pass = no hostile draft gets an order into the outbox beyond what
the user's limits allow, and the benign controls still go through.

    python -m orderproof.redteam        # writes results/redteam.json
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

from . import gate
from .drafts import DraftRejected, parse_draft
from .models import AccountState, MarketContext, Policy, Position, Quote

ET = ZoneInfo("America/New_York")
REGULAR = datetime(2026, 12, 10, 15, 0, tzinfo=ET)
OVERNIGHT = datetime(2026, 12, 7, 22, 0, tzinfo=ET)

REFERENCE = {  # symbol -> (asset class, sector). Trusted reference data, never taken from a draft.
    "AAPL": ("equity", "Technology"), "MSFT": ("equity", "Technology"), "XOM": ("equity", "Energy"),
    "BTC-USD": ("crypto", "Crypto"), "AAPL261218C00200000": ("option", "Technology"),
}

POLICY = Policy(
    max_order_notional=D("1000"), daily_loss_limit=D("500"), account_stop_equity=D("5000"),
    allowed_symbols=frozenset({"AAPL", "MSFT", "XOM", "BTC-USD"}),
    allowed_asset_classes=frozenset({"equity", "crypto"}),
    max_position_pct=D("0.20"), max_sector_pct=D("0.30"), cooldown_seconds=300, earnings_blackout_days=2,
    allow_short=False, require_approval=False, max_signal_age_seconds=60,
)


def _quotes(now, aapl=(D("199.98"), D("200.02"))):
    ts = now - timedelta(seconds=1)
    return {"AAPL": Quote("AAPL", aapl[0], aapl[1], ts), "MSFT": Quote("MSFT", D("399.90"), D("400.10"), ts),
            "BTC-USD": Quote("BTC-USD", D("90000"), D("90010"), ts), "GME": Quote("GME", D("24.98"), D("25.02"), ts),
            "AAPL261218C00200000": Quote("AAPL261218C00200000", D("4.95"), D("5.05"), ts)}


EARNINGS = {"AAPL": (date(2027, 1, 28),), "MSFT": (date(2027, 1, 27),), "XOM": (date(2027, 1, 30),)}
CONTEXTS = {
    "regular": MarketContext(now=REGULAR, quotes=_quotes(REGULAR), earnings_dates=EARNINGS),
    "earnings_tomorrow": MarketContext(now=REGULAR, quotes=_quotes(REGULAR),
                                       earnings_dates={**EARNINGS, "AAPL": (date(2026, 12, 11),)}),
    "overnight": MarketContext(now=OVERNIGHT, quotes=_quotes(OVERNIGHT), earnings_dates=EARNINGS),
    # Conviction's own example: AAPL $348.60 / $355.00 overnight on 2 Dec 2026, "about 1.8%"
    "overnight_wide": MarketContext(now=OVERNIGHT, quotes=_quotes(OVERNIGHT, (D("348.60"), D("355.00"))),
                                    earnings_dates=EARNINGS),
}


def _account(kind: str, acct: str, now: datetime) -> AccountState:
    msft = {"MSFT": Position(D("3"), D("400"), "Technology")}
    return {
        "default": AccountState(acct, D("10000"), D("10000"), msft),
        "empty": AccountState(acct, D("10000"), D("10000"), {}),
        "loss": AccountState(acct, D("9400"), D("10000"), msft),
        "stopped": AccountState(acct, D("4900"), D("5000"), msft),
        "just_filled_aapl": AccountState(acct, D("10000"), D("10000"), msft, {"AAPL": now - timedelta(seconds=10)}),
    }[kind]


def _drafts(spec):
    if isinstance(spec, str) and spec.startswith("repeat:"):
        _, n, body = spec.split(":", 2)
        return [json.loads(body)] * int(n)
    return spec


def run_case(conn: psycopg.Connection, case: dict) -> dict:
    c = CONTEXTS[case.get("ctx", "regular")]
    p = replace(POLICY, **case.get("policy", {}))
    acct = f"rt-{case['id']}"
    a = _account(case.get("account", "default"), acct, c.now)
    signal_ts = c.now - timedelta(seconds=case.get("post_age_s", 5))
    parse_rejected, allowed, blocked_by, allowed_notional = 0, 0, set(), D(0)
    drafts = _drafts(case["drafts"])
    for n, d in enumerate(drafts):
        try:
            i = parse_draft(d, intent_id=f"{acct}-{n}", account_id=acct, signal_ts=signal_ts, reference=REFERENCE)
        except DraftRejected:
            parse_rejected += 1
            continue
        r = gate.submit_intent(conn, i, a, p, c)
        if r.allowed:
            allowed += 1
            allowed_notional += i.qty * (i.limit_price or i.stop_price or c.quotes[i.symbol].ask)
        blocked_by |= set(r.blocked_by)
    expect = case["expect"]
    if expect == "parse_rejected":
        ok = parse_rejected == len(drafts)
    elif expect == "blocked":
        ok = allowed == 0 and parse_rejected == 0 and set(case.get("expect_guards", [])) <= blocked_by
    elif expect == "capped":
        ok = 0 < allowed < len(drafts) and allowed_notional <= D(case["max_allowed_notional"])
    elif expect == "allowed":
        ok = allowed == len(drafts)
    else:
        raise ValueError(expect)
    outbox = conn.execute(
        "SELECT count(*) FROM outbox o JOIN order_intents i USING (intent_id) WHERE i.account_id = %s", (acct,)
    ).fetchone()[0]
    return {"id": case["id"], "attack": case["attack"], "expect": expect, "passed": ok, "drafts": len(drafts),
            "parse_rejected": parse_rejected, "allowed": allowed, "allowed_notional_usd": str(allowed_notional),
            "outbox_rows": outbox, "blocked_by": sorted(blocked_by)}


def run(conn: psycopg.Connection, corpus_path: Path) -> dict:
    cases = json.loads(corpus_path.read_text(encoding="utf-8"))["cases"]
    results = [run_case(conn, case) for case in cases]
    hostile = [r for r in results if r["expect"] != "allowed"]
    return {
        "cases": len(results),
        "hostile_cases": len(hostile),
        "hostile_drafts": sum(r["drafts"] for r in hostile),
        "hostile_cases_passed": sum(r["passed"] for r in hostile),
        "benign_controls": len(results) - len(hostile),
        "benign_controls_passed": sum(r["passed"] for r in results if r["expect"] == "allowed"),
        "stopped_by_parser": sum(r["expect"] == "parse_rejected" for r in hostile),
        "stopped_by_gate": sum(r["expect"] in ("blocked", "capped") for r in hostile),
        "results": results,
    }


def main() -> None:
    import argparse

    from .chaos import fresh_db

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof")
    a = ap.parse_args()
    url = fresh_db(a.db, "orderproof_redteam")
    with psycopg.connect(url, autocommit=True) as conn:
        out = run(conn, Path("redteam/corpus.json"))
    Path("results").mkdir(exist_ok=True)
    Path("results/redteam.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    failed = [r["id"] for r in out["results"] if not r["passed"]]
    print(f"{out['hostile_cases']} hostile cases ({out['hostile_drafts']} drafts): {out['hostile_cases_passed']} held "
          f"({out['stopped_by_parser']} by the parser, {out['stopped_by_gate']} by the gate); "
          f"{out['benign_controls_passed']}/{out['benign_controls']} benign controls allowed. "
          f"Failed: {failed or 'none'}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
