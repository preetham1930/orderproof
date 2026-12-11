"""Break every guard on purpose and prove the tests notice.

For each guard in orderproof.guards.REGISTRY (plus the gate's fail-closed rule), run the guard tests
with that one guard replaced by "always yes". A break is *caught* when at least one test fails.
Writes results/guard_breaks.csv and prints the exact counts. Exit code 0 only if every break is caught.

Usage:  python scripts/break_guards.py
"""

from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from orderproof.guards import REGISTRY  # noqa: E402

TESTS = ["tests/test_guards.py", "tests/test_guards_properties.py", "tests/test_session.py"]


def run(target: str | None) -> tuple[int, int]:
    env = dict(os.environ)
    env.pop("ORDERPROOF_BREAK", None)
    if target:
        env["ORDERPROOF_BREAK"] = target
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *TESTS],
        cwd=ROOT, env=env, capture_output=True, text=True,
    ).stdout
    failed = int(m.group(1)) if (m := re.search(r"(\d+) failed", out)) else 0
    passed = int(m.group(1)) if (m := re.search(r"(\d+) passed", out)) else 0
    return failed, passed


def main() -> int:
    base_failed, base_passed = run(None)
    if base_failed:
        print(f"baseline is not green ({base_failed} failed); fix that first")
        return 2
    targets = [name for name, _ in REGISTRY] + ["fail_open"]
    rows = []
    for t in targets:
        failed, passed = run(t)
        rows.append({"break": t, "tests_failed": failed, "tests_passed": passed, "caught": failed > 0})
        print(f"{t:22s} {'CAUGHT' if failed else 'MISSED'}  ({failed} tests failed)")
    caught = sum(r["caught"] for r in rows)
    out = ROOT / "results" / "guard_breaks.csv"
    out.parent.mkdir(exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["break", "tests_failed", "tests_passed", "caught"])
        w.writeheader()
        w.writerows(rows)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    print(
        f"\n{len(REGISTRY)} guards + 1 fail-closed rule = {len(rows)} breaks; {caught} caught, "
        f"{len(rows) - caught} missed. Baseline: {base_passed} tests passed. ({stamp})"
    )
    return 0 if caught == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
