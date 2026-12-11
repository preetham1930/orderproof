# results/

Every number in the top-level README comes from a file in this folder. Re-create them with the commands below.

**Machine for the recorded runs (11 Dec 2026, re-recorded after the review fixes):** laptop with an Intel i7-11800H (8 cores) and 16 GB RAM, Windows 11
Home. PostgreSQL 16 runs in Docker Desktop (WSL2). The broker simulator and the workers are separate Python 3.11
processes on the same machine and talk over localhost HTTP. There is **no real network and no real broker**,
so the latency numbers measure this code's own overhead (database writes + one local HTTP call), not a broker
round trip.

| File | Command | What it shows |
|---|---|---|
| `guard_breaks.csv` | `python scripts/break_guards.py` | Each of the 14 guards, plus the fail-closed rule, replaced by "always yes"; how many tests fail |
| `chaos_kill.json` | `python -m orderproof.chaos --scenario kill --orders 500` | 500 orders, 4 worker processes, 40 hard kills. The broker holds each accepted order 150 ms before answering, so kills land after acceptance |
| `chaos_timeouts.json` | `... --scenario timeouts --orders 500` | The first 60 accepted orders are answered after the client's 1 s timeout |
| `chaos_storm.json` | `... --scenario storm --orders 500` | The broker allows 40 requests/s in total; everything else gets 429 + Retry-After |
| `chaos_throughput.json` | `... --scenario throughput --orders 2000` | No faults: orders per second and claim-to-ack latency |
| `chaos_broken_claim.json` | `... --scenario broken_claim --orders 500` | **Negative control, expected to fail:** workers with `FOR UPDATE SKIP LOCKED` removed from the claim |

All chaos runs use the simulator with its own duplicate check (`client_order_id` uniqueness) **switched off**,
so any duplicate the outbox lets through would show up as a second broker order.

Field meanings:
- `hard_kills`: workers killed with TerminateProcess (Windows) / SIGKILL (Linux). No cleanup code runs.
- `rows_abandoned_mid_send`: outbox rows left in `sending` by a worker, counted right after it was killed (per
  worker incarnation, so no row is counted twice). This can **undercount**: an earlier run said 22 while 23 rows
  were reconciled afterwards (the run recorded here agrees: 23 and 23). The likely cause (not verified) is a claim whose
  COMMIT reached Postgres just after the kill. The README therefore quotes the reconcile events, which come from the
  database and are exact.
- `events.reconciled_found`: rows whose order was found at the broker by `client_order_id` and recorded without
  a second POST.
- `intents_with_more_than_one_broker_order`, `broker_orders_beyond_one_per_intent`, `intents_with_no_broker_order`:
  read from the simulator, which is the system of record here, not from our own database.
- `last_claim_to_ack_ms`: per order, from the last `claimed` event to the `acked` event (database clock), p50 and
  p99 over all orders in the run. It excludes time spent waiting in the queue.
- `orders_per_s`: orders queued divided by wall time from starting the workers to the last order reaching a
  final state.
