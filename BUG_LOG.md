# BUG_LOG

Bugs found during the build: what was wrong, how it was found, the fix, and the lesson. Small ones count,
because the habit of checking is the point. Each one was found by a measurement, a cross-check or a diff review
before the milestone was committed.

## Entries

### 2026-12-11 · M1 · property test that proved almost nothing
- **What was wrong:** a Hypothesis test, "whenever the gate allows an order, an independent oracle finds no rule
  broken", over 3,000 generated orders. It passed first time.
- **How it was found:** a first-time pass on a property test is a reason to look, not to relax. Counting with
  `--hypothesis-show-statistics` showed the gate allowed **0.19%** of generated orders (about 6 of 3,000),
  because the generators drew quantities and prices from ranges so wide that almost everything was blocked.
  The property was true but close to vacuous.
- **Fix:** generators now draw near-valid orders around real prices (6.82% allowed in the recorded run), and a
  new test fails if fewer than 5% of generated orders are allowed.
- **Lesson:** a passing test only means something if it could have failed. Measure how often the interesting
  branch actually runs.

### 2026-12-11 · M4 · a kill counter that counted the same rows twice
- **What was wrong:** the chaos harness reported "36 of 40 kills abandoned a send" while only 23 orders were
  reconciled afterwards. Both numbers looked plausible on their own.
- **How it was found:** the two numbers should describe the same rows, so they were compared, and they didn't
  agree. Cause: a restarted worker reused its slot's id (`w2`), and the harness counted abandoned rows by that
  id. With 3 s leases and a kill every 0.2–0.6 s, rows abandoned by an earlier `w2` were still `sending` and were
  counted again when the next `w2` was killed.
- **Fix:** every restart gets a new id (`w2g0`, `w2g1`, ...). Rerun: 23 rows abandoned mid-send, 23 reconciled
  from the broker, 0 resent.
- **Lesson:** when two counters describe the same thing, make them agree before believing either.

### 2026-12-11 · M5 · a new guard that the break script could not see
- **What was wrong:** M5 added two guards (`session_rules`, `quote_quality`) and their tests in a new file,
  `tests/test_session.py`. The milestone was green (145 tests passed).
- **How it was found:** rerunning `scripts/break_guards.py` after adding guards: **14 of 15 breaks caught,
  1 missed**. `session_rules` was always-yes and nothing failed, because the script only ran `test_guards.py`
  and `test_guards_properties.py`.
- **Fix:** the script now runs `tests/test_session.py` too. Rerun: 15 breaks, 15 caught.
- **Lesson:** "all tests pass" and "every guard is tested" are different claims. Only the second needs the
  break script.

### 2026-12-11 · M7 · copies briefly visible to the wrong broker's workers
- **What was wrong:** `fan_out` called the gate (which commits the outbox row with `broker='default'`) and then
  ran a separate `UPDATE outbox SET broker = ...`. All fan-out tests passed.
- **How it was found:** reading the diff before committing. Between the two statements the row was committed and
  claimable by any `default` worker, which would send a follower's copy to the wrong broker. No test could see
  it, because the tests never ran a `default` worker at the same time.
- **Fix:** the gate takes `broker` and writes it in the same transaction as the outbox row. The race is closed by
  construction (one transaction), **not proven by a test**: the regression test only checks the end state (a
  `default` worker sees none of the copies), and it would also have passed on the old code, because the test
  runs its statements one after another.
- **Lesson:** "write, commit, then fix up" is a race even when every test passes. Anything a worker can read must
  be complete at the moment it commits.
