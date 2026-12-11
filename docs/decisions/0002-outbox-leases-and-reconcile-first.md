# 0002: Transactional outbox, leases, and "look it up before you send it again"

Status: Accepted · Date: 2026-12-11 · Author: Preetham Kukkadapu

## Context
Form ADV risks R1/R2: an order "missed, duplicated, delayed". R4: broker outages, rate limits, rejects. The
hard case is a send whose outcome we don't know: the HTTP call timed out, or the worker died between the
broker accepting the order and our database recording it. Resending blindly can double an order; giving up
can miss one.

## Options
1. Send inside the database transaction that holds the row lock. If the worker dies, Postgres drops the lock,
   the row looks untouched, and another worker resends. Correct only if the broker dedupes perfectly.
2. Claim (commit a lease), send, record. After a crash or timeout, reconcile from the broker before resending.
3. Same as 2, and rely on the broker's client_order_id uniqueness as the only protection.

## Decision
Option 2, with the broker's uniqueness as a backstop (not the main mechanism):
- The intent, its guard decisions and the outbox row are written in one transaction (the gate).
- Workers claim with `FOR UPDATE SKIP LOCKED`, commit a lease with a random token, and fence every later
  write on that token. A worker that lost its lease writes nothing (logged `stale_write_ignored`) and
  re-checks its lease just before sending.
- `client_order_id` is derived from the intent id, so every attempt by every worker uses the same id.
- After `unknown` or an expired lease: look the order up by `client_order_id`. Found: record it. Not found:
  send. Lookup failed: stay `unknown`, back off, try again. Never guess.
- A 429 means "not taken": wait `Retry-After`, then send normally. A reject is final.

## Consequences
Lease (10 s) much longer than the HTTP timeout (2 s) means a live worker finishes or times out before
anyone may take over. Remaining window: a request delayed in the network longer than the lease could
arrive after another worker looked it up and resent. The broker's client_order_id uniqueness catches that
case; the chaos tests (M4) run with that broker check **switched off** to show the outbox alone holds in
the cases we can produce. There is no "give up" state for `unknown`: an order whose fate can't be
confirmed stays visible as unknown until the broker answers. That needs an alert in a real system.

## How we'd know it's wrong
Any run in which the broker holds more than one order for one intent, or an allowed intent ends with no
broker order and no `rejected` state.

## Amended 2026-12-11, after review
- **"Acked" is not "filled".** The outbox now records what the broker last said about an order (status, filled
  quantity, when it was heard), and the gate counts an accepted order against the limits for what is still open
  plus anything filled after the account snapshot, until the broker says it is done (`gate.uncounted_qty`).
  Workers refresh open orders while idle (`worker.refresh_status`). Because the fill time and the snapshot time
  come from different clocks, a fill heard within 2 s of the snapshot still counts: errors can only block.
- **A reply that says "accepted" with no order id** is treated as unknown and reconciled, not recorded as acked.
- **The worker loop survives one bad step:** it logs, backs off, reconnects if the database dropped, and carries
  on. The row it held keeps its lease and is reconciled like any abandoned send.
