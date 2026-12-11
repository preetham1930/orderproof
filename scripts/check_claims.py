"""Check that every number the README states matches the results file it cites, and that every test that
FOR_CONVICTION.md names exists. Run before anything is sent to anyone. Exit 0 only if all claims hold.

    python scripts/check_claims.py
"""

from __future__ import annotations

import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
R = ROOT / "results"


def j(name: str) -> dict:
    return json.loads((R / name).read_text(encoding="utf-8"))


kill, tmo, storm, thr, broken, rt = (j("chaos_kill.json"), j("chaos_timeouts.json"), j("chaos_storm.json"),
                                     j("chaos_throughput.json"), j("chaos_broken_claim.json"), j("redteam.json"))
breaks = list(csv.DictReader((R / "guard_breaks.csv").open()))
reconciled_after_kill = kill["events"]["reconciled_found"] + kill["events"]["reconciled_not_found"]

# (text that must appear in README, value from results that must make it true)
CLAIMS = [
    ("**40 hard kills**", kill["hard_kills"] == 40),
    (f"**{kill['orders_queued']} broker orders, {kill['broker_post_requests']} POSTs, 0 duplicates, 0 lost**",
     kill["broker_orders_accepted"] == kill["orders_queued"] == kill["broker_post_requests"]
     and kill["intents_with_more_than_one_broker_order"] == 0 and kill["intents_with_no_broker_order"] == 0),
    (f"{reconciled_after_kill} sends were reconciled after a kill: {kill['events']['reconciled_found']} were already "
     f"at the broker", True),
    (f"{kill['events']['reconciled_not_found']} had not arrived yet",
     kill["broker_post_requests"] == kill["orders_queued"]),  # whatever had not arrived was sent exactly once
    ("for 60 orders it has already accepted", tmo["faults"]["hold_after_accept_count"] == 60),
    (f"{tmo['events']['reconciled_found']} reconciled by lookup, 0 resent, {tmo['broker_post_requests']} POSTs for "
     f"{tmo['orders_queued']} orders", tmo["broker_post_requests"] == tmo["orders_queued"]),
    (f"{storm['broker_429s']:,} responses were 429; 0 duplicates, 0 lost",
     storm["intents_with_more_than_one_broker_order"] == 0 and storm["intents_with_no_broker_order"] == 0),
    ("rate limit of 40 requests/s", storm["faults"]["rate_limit_per_s"] == 40),
    (f"{broken['broker_orders_accepted']} broker orders for {broken['orders_queued']} intents "
     f"({broken['broker_orders_beyond_one_per_intent']} extra, across "
     f"{broken['intents_with_more_than_one_broker_order']} intents)", not broken["passed"]),
    (f"{thr['orders_per_s']} orders/s; claim-to-ack p50 {thr['last_claim_to_ack_ms']['p50']} ms, "
     f"p99 {thr['last_claim_to_ack_ms']['p99']} ms", thr["passed"]),
    (f"{thr['orders_queued']:,} orders, 4 workers", thr["worker_processes"] == 4),
    (f"**{len(breaks) - 1} guards**", True),
    (f"**{len(breaks)} breaks, {sum(r['caught'] == 'True' for r in breaks)} caught**",
     all(r["caught"] == "True" for r in breaks)),
    (f"**{rt['hostile_cases']} hostile posts** ({rt['hostile_drafts']} strategy drafts)", True),
    (f"**{rt['hostile_cases_passed']} held** ({rt['stopped_by_parser']} by the draft parser, "
     f"{rt['stopped_by_gate']} by the gate); {rt['benign_controls_passed']} of {rt['benign_controls']} benign "
     "controls allowed", rt["hostile_cases_passed"] == rt["hostile_cases"]),
    # the headline strip at the top of the README
    (f"across {kill['hard_kills']} hard worker kills, {kill['orders_queued']} orders",
     kill["intents_with_more_than_one_broker_order"] == 0 and kill["intents_with_no_broker_order"] == 0),
    (f"**{sum(r['caught'] == 'True' for r in breaks)} / {len(breaks)}** guard breaks caught",
     all(r["caught"] == "True" for r in breaks)),
    (f"**{rt['hostile_cases_passed']} / {rt['hostile_cases']}** hostile posts held",
     rt["hostile_cases_passed"] == rt["hostile_cases"]),
]


def main() -> int:
    bad = 0
    for text, holds in CLAIMS:
        present = text in README
        ok = present and holds
        bad += not ok
        flags = ("" if present else "[not in README] ") + ("" if holds else "[results disagree] ")
        print(f"{'OK ' if ok else 'BAD'} {flags}{text}")
    tests_text = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "tests").glob("test_*.py"))
    named = set(re.findall(r"::(test_\w+)", (ROOT / "FOR_CONVICTION.md").read_text(encoding="utf-8")))
    for t in sorted(named):
        ok = re.search(rf"def {t}\(", tests_text) is not None
        bad += not ok
        print(f"{'OK ' if ok else 'BAD'} FOR_CONVICTION names test {t}")
    m = re.search(r"(\d+) tests passed", README)
    print(f"NOTE README says {m.group(1) if m else '?'} tests passed: confirm with `pytest -q` (not checked here)")
    print(f"\n{len(CLAIMS) + len(named)} claims checked, {bad} bad")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
