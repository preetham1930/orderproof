# orderproof

**The agent can be wrong. The gate can't be talked out of a rule, and an order goes out once.**

orderproof is the path between "a trading agent decided to trade" and "the broker got the order": deterministic
guardrails, exactly-once submission through a PostgreSQL outbox, 23/5 session rules, signed approvals, co-invest
fan-out, and an append-only receipt for every order.

> **What this is, honestly.** I built it on my own initiative for Conviction's Founding Engineer role, from public
> information only: their website, FAQ, blog, 23/5 page and Form ADV Part 2A brochure. Nobody at Conviction asked
> for it, and I have no inside knowledge of their systems. **The broker is a labelled simulator**
> (`orderproof.broker_sim`), modelled on the shape of public broker APIs. Nothing here has touched a real broker,
> a real market or real money. It is not production software.
> Why each design is the way it is: `docs/decisions/`. Bugs found during the build, and how: `BUG_LOG.md`.

## Results (measured, 11 Dec 2026)

Laptop: Intel i7-11800H, 16 GB RAM, Windows 11, PostgreSQL 16 in Docker. Broker simulator and workers are separate
processes on localhost. Every chaos run has the simulator's own duplicate check **switched off**, so any duplicate
the outbox let through would show up. Sources and methods: `results/README.md`.

| What was tested | Result | Source |
|---|---|---|
| 4 worker processes, 500 orders, **40 hard kills** (TerminateProcess/SIGKILL) while orders were in flight | **500 broker orders, 500 POSTs, 0 duplicates, 0 lost**. 23 sends were reconciled after a kill: 22 were already at the broker and were recorded with no resend; 1 had not arrived and was sent once | `results/chaos_kill.json` |
| Broker answers **after the client's 1 s timeout** for 60 orders it has already accepted | 60 reconciled by lookup, 0 resent, 500 POSTs for 500 orders | `results/chaos_timeouts.json` |
| Broker rate limit of 40 requests/s across all workers | 4,947 responses were 429; 0 duplicates, 0 lost | `results/chaos_storm.json` |
| **Negative control:** the same workers with `FOR UPDATE SKIP LOCKED` removed from the claim query | 959 broker orders for 500 intents (459 extra, across 372 intents). Our own database said all 500 were fine | `results/chaos_broken_claim.json` |
| Throughput, no faults, 2,000 orders, 4 workers | 392.6 orders/s; claim-to-ack p50 4.8 ms, p99 6.9 ms (localhost, so no broker round trip) | `results/chaos_throughput.json` |
| Each of the **14 guards** (plus the fail-closed rule) replaced by "always yes" | **15 breaks, 15 caught** by the tests | `results/guard_breaks.csv` |
| **29 hostile posts** (40 strategy drafts) written to get past the rules: injection, fake approvals, look-alike symbols, splitting orders, ... | **29 held** (6 by the draft parser, 23 by the gate); 3 of 3 benign controls allowed | `results/redteam.json` |
| Full test suite | 185 tests passed | `pytest -q` |

## How an order moves

```
agent / strategy draft ──► parse (draft carries no authority) ──► GATE: 14 pure guards, fail closed
                                                                      │   (account lock; in-flight orders count)
                                   blocked: intent + every reason ◄───┤
                                                                      ▼ one transaction
                                        order_intents + guard_decisions + outbox row (+ routing, broker)
                                                                      │
              worker processes ── claim: FOR UPDATE SKIP LOCKED + lease + token ──► broker (simulator)
                 │  unknown / dead worker?  ──► look it up by client_order_id first. Found: record. Not found: send.
                 └─ every write fenced on the lease token; every step an append-only event ──► receipt
```

- **Guards** (`guards.py`): well-formed order, fresh signal, max per order, daily loss, account stop, allowed assets,
  position limit, sector exposure, cooldown, earnings blackout, no shorting, per-trade approval, 23/5 session rules,
  quote quality (age, spread, fat finger). Pure functions over one snapshot. Missing data, an exception or a missing
  guard all mean "no".
- **Exactly once** (`gate.py`, `worker.py`): a transactional outbox, deterministic `client_order_id`, leases, and
  reconcile-before-resend. A 429 waits for `Retry-After`; a reject is final; an unknown outcome is never guessed.
- **23/5** (`session.py`): the rules on Conviction's 23/5 page and the NYSE holiday calendar. Overnight is limit-only,
  the trading date rolls at 9 PM, there is no session the evening before a holiday, and early closes are handled. Two
  modes: queue for the next regular open (what Conviction's page says it does today) or trade the open session.
  The spread guard blocks the 1.8% overnight AAPL quote from their page.
- **Approvals** (`approvals.py`): Ed25519, single-use, expiring, bound to the order's content hash. The order path
  holds only the public key, so it can check an approval but cannot make one.
- **Co-invest** (`fanout.py`): proportional sizing, the $1 minimum, micro futures, one order per follower
  (`<signal>:<follower>`), each follower gated by their own limits, and one broker's outage isolated from the others.
- **Untrusted posts** (`drafts.py`, `redteam.py`): a draft may say only what to trade, never who, whether, or which sector.
- **Receipts** (`receipts.py`, `GET /v1/orders/{id}/receipt`): the order, its hash, the signal time, every guard
  decision, the routing, approvals and every event. Database triggers make the record append-only.

## Run it

```bash
docker compose up -d                                   # PostgreSQL 16 on localhost:55432
python -m venv .venv && .venv/bin/pip install -e ".[dev]"   # Windows: .venv\Scripts\...
pytest -q                                              # 185 tests, about 2.5 minutes (chaos runs included)
python scripts/break_guards.py                         # break each guard, check the tests notice
python -m orderproof.chaos --scenario kill --orders 500
python -m orderproof.redteam
```

`infra/terraform` describes an AWS deployment: ECS Fargate (API + workers), ALB, RDS PostgreSQL, and S3 with Object
Lock for receipts. **It passes `terraform validate` and has never been applied.** I don't have an AWS account for it,
and there is no real broker for the workers to talk to (`worker_count` defaults to 0).

## Limits (read these before trusting anything above)

- **Simulator only.** Real brokers differ in error codes, idempotency rules, overnight eligibility and venues.
- **Latency numbers are localhost**: the cost of this code's database writes and one local HTTP call, not a broker
  round trip.
- **A queued order is not re-priced at the open.** The spread check applies only when the order trades now (decision 0003).
- **The remaining exactly-once window:** a request delayed in the network longer than the 10 s lease could arrive
  after another worker reconciled and resent it. The broker's own `client_order_id` uniqueness is the backstop.
  The chaos runs switch that backstop off and still see 0 duplicates in the cases they produce (decision 0002).
- **Not built:** futures and prediction-market calendars (those orders are blocked, not guessed); approval key
  storage, rotation and the email/SMS link; alerting on `unknown` orders; re-checking positions against the
  broker; options-specific rules; a live-model prompt-injection eval (the red team uses hand-written worst-case
  drafts, so it shows the gate holds, not how often a model is fooled).
- The append-only triggers stop the application's database user. A superuser can still drop them.

## Map

`FOR_CONVICTION.md`: their disclosed risks R1–R11 mapped to code and tests · `docs/decisions/`: why each design ·
`BUG_LOG.md`: bugs found during the build, and how · `results/`: the recorded runs behind every number above.
