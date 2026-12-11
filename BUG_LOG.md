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

### 2026-12-11 · review · "acked" was treated as "filled"
- **What was wrong:** the gate counted an order the broker had accepted only if it was accepted after the account
  snapshot. That assumes an accepted order is a filled one. A resting limit order is accepted, still open, and in
  no position yet, so it dropped out of the limits: two $1,800 orders both passed a $2,000 position cap. The README
  said "orders in flight count against limits".
- **How it was found:** a code review before applying asked what "acked" means for a limit order, and a probe
  test reproduced it with the simulator leaving orders resting.
- **Fix:** the outbox keeps what the broker last said (status, filled quantity, when it was heard). An accepted
  order counts for what is still open plus anything filled after the snapshot, until the broker says it is done.
  Workers refresh open orders while idle. A fill heard within 2 s of the snapshot still counts, because the two
  times come from different clocks (see the next entry).
- **Lesson:** a state name is a claim. "Acked" says the broker has the order, not that the money is spent.

### 2026-12-11 · review · a test that passed alone and failed in the full run
- **What was wrong:** the new test for "a filled order stops counting" passed on its own and failed in the full
  suite. It compared a fill time written by Postgres's clock (in Docker) with a snapshot time from Python's clock.
- **How it was found:** the full suite was run twice before believing it.
- **Fix:** the test takes both times from the database. The code now treats a fill as part of a snapshot only if it
  was heard at least 2 s before it, so disagreeing clocks can only over-count (block), never let an order through.
- **Lesson:** two timestamps from two clocks are not comparable to the millisecond. Pick the direction errors go.

### 2026-12-11 · review · an approved co-invest copy lost its broker
- **What was wrong:** redeeming an approval wrote the outbox row without the follower's broker, so it went to the
  `default` broker's workers. Same class as the M7 entry above, in a different code path.
- **How it was found:** a code review asked where every outbox row gets its broker; a probe test reproduced it.
- **Fix:** the broker is stored with the intent at first submit and read from there by every later step
  (approval, release). The append-only trigger keeps it from changing.
- **Lesson:** after fixing a bug, look for the same bug in every other place that writes the same row.

### 2026-12-11 · review · "sell half" did not sell half
- **What was wrong:** co-invest sized every copy, sells included, by account ratio. Conviction's post says "they
  sell half the position, you sell half of yours". Once a follower's account had grown, a "sell half" sold their
  whole position; in other cases it would try to sell more than they held.
- **How it was found:** a code review read the sizing against the wording of the public Co-invest post.
- **Fix:** a leader order can say it closes a fraction of its position; each follower then closes that fraction of
  their own position (whole contracts for futures; the $1 minimum never goes beyond the whole position).
- **Lesson:** sizing a new position and sizing an exit are different rules. Test the exit separately.

### 2026-12-11 · review · smaller issues from the same review
- Copies were stamped with the current time, so a stale leader signal looked fresh to every follower. Copies now
  carry the leader's signal time.
- A leader order without a limit price crashed the fan-out loop part way through the followers. The leader order is
  now checked once, up front, and one follower's error no longer stops the others.
- An overnight order was sent at the open on the decision made the night before. Queued orders now wait as
  `queued`; at the open, `release_queued` gates them again on the account and quotes of the open.
- The worker loop stopped on the first unexpected error, for example a broker "accepted" reply with no order id.
  That reply is now treated as unknown and reconciled, and the loop logs errors and carries on.
- With short selling allowed, going from long 10 to short 5 counted as "reducing" a position, so it passed the
  daily loss limit. Crossing zero now counts as new risk.
- `fanout.status` matched copies with `LIKE`, so `_` or `%` in a signal id matched other signals. It now matches the
  exact prefix.
- The receipt API had no authentication behind a public load balancer (Terraform). Receipts now need a bearer
  token, the ALB is internal, and the token lives in Secrets Manager.
