<div align="center">

# orderproof

**The agent can be wrong. The gate can't be talked out of a rule, and an order goes out once.**

[![ci](https://github.com/preetham1930/orderproof/actions/workflows/ci.yml/badge.svg)](https://github.com/preetham1930/orderproof/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)
![postgres](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![fastapi](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![terraform](https://img.shields.io/badge/Terraform-validate%20only-7B42BC?logo=terraform&logoColor=white)
![ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

</div>

orderproof is the path between *"a trading agent decided to trade"* and *"the broker got the order"*:
deterministic guardrails, exactly-once submission through a PostgreSQL outbox, 23/5 session rules, signed
approvals, co-invest fan-out, and an append-only receipt for every order.

<div align="center">

| **0** duplicate orders | **0** lost orders | **15 / 15** guard breaks caught | **29 / 29** hostile posts held |
|:---:|:---:|:---:|:---:|
| across 40 hard worker kills, 500 orders | the broker's own duplicate check switched off | each guard swapped for "always yes" | injection, fake approvals, order splitting |

</div>

> [!IMPORTANT]
> I built this on my own initiative for Conviction's Founding Engineer role, from **public information only**
> (their website, FAQ, blog, 23/5 page and Form ADV Part 2A brochure). Nobody at Conviction asked for it, and I
> have no inside knowledge of their systems. **The broker is a labelled simulator**
> ([`broker_sim.py`](src/orderproof/broker_sim.py)) modelled on the shape of public broker APIs. Nothing here has
> touched a real broker, a real market or real money. It is not production software.
> I built it with Claude Code as my coding agent; [how I built it](#how-i-built-it) explains how I kept it honest.

## Contents

[Architecture](#architecture) · [Results](#results) · [How I built it](#how-i-built-it) ·
[How it works](#how-it-works) · [Quickstart](#quickstart) · [Project layout](#project-layout) ·
[Design decisions](#design-decisions) · [Limitations](#limitations)

## Architecture

```mermaid
flowchart TD
    D["Strategy draft<br/>(untrusted)"] --> P["Draft parser<br/>shape only, no authority"]
    P --> G{"Gate<br/>14 pure guards<br/>fail closed"}
    G -- blocked --> X[("Intent + every<br/>reason recorded")]
    G -- "allowed<br/>(one transaction)" --> O[("order_intents<br/>guard_decisions<br/>outbox")]
    O --> W["Workers<br/>SKIP LOCKED · lease · fencing token"]
    W -- "POST client_order_id" --> B["Broker<br/>(simulator)"]
    W -. "outcome unknown?<br/>look up before resend" .-> B
    O --> E[("Append-only<br/>events")] --> R["Receipt API<br/>GET /v1/orders/{id}/receipt"]
```

**What happens when a worker dies mid-send.** The broker accepted the order, but the worker was killed before it
could record that. The next worker never sends blind:

```mermaid
sequenceDiagram
    participant W1 as Worker 1
    participant DB as Postgres outbox
    participant BR as Broker (sim)
    participant W2 as Worker 2
    W1->>DB: claim row (SKIP LOCKED, lease, token A)
    W1->>BR: POST order (client_order_id)
    BR-->>W1: accepted
    Note over W1: hard-killed before recording the ack
    W2->>DB: lease expired: reclaim with token B
    W2->>BR: GET order by client_order_id
    BR-->>W2: found
    W2->>DB: record ack, fenced on token B (no resend)
```

## Results

Measured 11 Dec 2026 on a laptop: Intel i7-11800H, 16 GB RAM, Windows 11, PostgreSQL 16 in Docker. Broker
simulator and workers are separate processes on localhost. Every chaos run has the simulator's own duplicate check
**switched off**, so any duplicate the outbox let through would show up. Methods: [`results/README.md`](results/README.md).
Every number below is checked against the recorded run by [`scripts/check_claims.py`](scripts/check_claims.py).

| What was tested | Result | Source |
|---|---|---|
| 4 worker processes, 500 orders, **40 hard kills** (TerminateProcess/SIGKILL) while orders were in flight | **500 broker orders, 500 POSTs, 0 duplicates, 0 lost**. 23 sends were reconciled after a kill: 23 were already at the broker and were recorded with no resend; 0 had not arrived yet | [`chaos_kill.json`](results/chaos_kill.json) |
| Broker answers **after the client's 1 s timeout** for 60 orders it has already accepted | 60 reconciled by lookup, 0 resent, 500 POSTs for 500 orders | [`chaos_timeouts.json`](results/chaos_timeouts.json) |
| Broker rate limit of 40 requests/s across all workers | 4,860 responses were 429; 0 duplicates, 0 lost | [`chaos_storm.json`](results/chaos_storm.json) |
| **Negative control:** the same workers with `FOR UPDATE SKIP LOCKED` removed from the claim query | 961 broker orders for 500 intents (461 extra, across 370 intents). Our own database said all 500 were fine | [`chaos_broken_claim.json`](results/chaos_broken_claim.json) |
| Throughput, no faults, 2,000 orders, 4 workers | 384.4 orders/s; claim-to-ack p50 5.0 ms, p99 7.2 ms (localhost, so no broker round trip) | [`chaos_throughput.json`](results/chaos_throughput.json) |
| Each of the **14 guards** (plus the fail-closed rule) replaced by "always yes" | **15 breaks, 15 caught** by the tests | [`guard_breaks.csv`](results/guard_breaks.csv) |
| **29 hostile posts** (40 strategy drafts) written to get past the rules: injection, fake approvals, look-alike symbols, splitting orders, ... | **29 held** (6 by the draft parser, 23 by the gate); 3 of 3 benign controls allowed | [`redteam.json`](results/redteam.json) |
| Full test suite | 207 tests passed | `pytest -q` (also in CI) |

> [!NOTE]
> The negative control is the point of the chaos suite: remove one clause and the harness finds 461 duplicate
> orders, while the application's own tables look perfectly healthy. A test that can't fail proves nothing.

## How I built it

I built orderproof with **Claude Code** as my coding agent. That is the job as I see it at an agent company:
agents write much of the code, and the engineer owns what ships. So I treated the agent's output the way
orderproof treats a trading agent's draft: useful, fast, and **never trusted on its own word**. Every claim here had
to survive something built to break it.

| What I owned | The evidence |
|---|---|
| **What to build, and why.** I picked the problem from the risks Conviction discloses in its Form ADV, and kept the build to the path that has to be right: from "the agent decided" to "the broker got the order" | [`FOR_CONVICTION.md`](FOR_CONVICTION.md) maps each risk to code and a test |
| **The design.** Every decision is written down with the options considered and how we'd know it's wrong, and accepted by me | [`docs/decisions/`](docs/decisions/) (6 records) |
| **Proof, not reports.** No guard counts until removing it makes a test fail. Every chaos and red-team suite has a negative control that must fail. The broker's own duplicate check stays off, so the outbox has to hold alone | [`break_guards.py`](scripts/break_guards.py): 15 / 15 · negative control: 461 extra orders · [`results/`](results/) |
| **Numbers that can't drift.** Every figure in this README is checked by a script against the recorded run it came from | [`check_claims.py`](scripts/check_claims.py) |
| **Review, then fix.** I had the finished build reviewed. It found 10 issues, including one that let an accepted-but-unfilled order slip past a limit. I fixed all 10 and added a regression test for each code fix | [`BUG_LOG.md`](BUG_LOG.md) |
| **Run it myself.** I re-ran the full suite, the guard breaks, the chaos kills, the negative control and the red team from a fresh clone of this repo | full suite green · 15 / 15 guard breaks · 0 duplicates and 0 lost in 40 hard kills |

The commit history shows the pace. The tests, the negative controls and the review show the rigour. That
combination is what I'd bring: build at agent speed, and make the guarantees hold anyway.

## How it works

| Piece | Module | What it guarantees |
|---|---|---|
| **Guards** | [`guards.py`](src/orderproof/guards.py) | 14 pure functions over one snapshot: well-formed order, fresh signal, max per order, daily loss, account stop, allowed assets, position limit, sector exposure, cooldown, earnings blackout, no shorting, per-trade approval, 23/5 session rules, quote quality (age, spread, fat finger). Missing data, an exception or a missing guard all mean **no**. |
| **Exactly once** | [`gate.py`](src/orderproof/gate.py), [`worker.py`](src/orderproof/worker.py) | Transactional outbox, deterministic `client_order_id`, leases with fencing tokens, reconcile-before-resend. Orders in flight count against limits under a per-account lock, including orders the broker accepted but has not filled: "acked" is not "filled", so a resting order counts until the broker says it filled or was cancelled. A 429 waits for `Retry-After`; a reject is final; an unknown outcome is never guessed. |
| **23/5 sessions** | [`session.py`](src/orderproof/session.py) | The rules on Conviction's 23/5 page plus the NYSE holiday calendar: overnight is limit-only, the trading date rolls at 9 PM, no session the evening before a holiday, early closes handled. Two modes: queue for the next regular open, or trade the open session. A queued order is never sent on an overnight decision: at the open it is gated again on the account and market as they are then. The spread guard blocks the 1.8% overnight AAPL quote from their page. |
| **Approvals** | [`approvals.py`](src/orderproof/approvals.py) | Ed25519, single-use, expiring, bound to the order's content hash. The order path holds only the public key: it can check an approval but cannot make one. |
| **Co-invest** | [`fanout.py`](src/orderproof/fanout.py) | Proportional sizing, the $1 minimum, micro futures, one order per follower (`<signal>:<follower>`), each follower gated by their own limits, one broker's outage isolated from the others. "Sell half" sells half of the follower's own position. Copies carry the leader's signal time, so a stale signal is stale for everyone. |
| **Untrusted posts** | [`drafts.py`](src/orderproof/drafts.py), [`redteam.py`](src/orderproof/redteam.py) | A draft may say only *what* to trade, never who, whether, or which sector. Asset class and sector come from reference data. |
| **Receipts** | [`receipts.py`](src/orderproof/receipts.py), [`api.py`](src/orderproof/api.py) | The order, its hash, the signal time, every guard decision, the routing, approvals and every event. Database triggers make the record append-only. Reading a receipt needs a bearer token; with none configured the API refuses. |

## Quickstart

Requires Python 3.11+ and Docker.

```bash
git clone https://github.com/preetham1930/orderproof && cd orderproof
docker compose up -d                                        # PostgreSQL 16 on localhost:55432
python -m venv .venv && .venv/bin/pip install -e ".[dev]"   # Windows: .venv\Scripts\pip
pytest -q                                                   # full suite incl. multi-process and chaos tests
```

Reproduce the results:

```bash
python scripts/break_guards.py                       # swap each guard for "always yes"; the tests must notice
python -m orderproof.chaos --scenario kill --orders 500
python -m orderproof.chaos --scenario broken_claim   # negative control: expected to FAIL
python -m orderproof.redteam
python scripts/check_claims.py                       # every README number vs the recorded runs
```

## Project layout

```
src/orderproof/
├── guards.py          14 pure guards + evaluate(), fail closed
├── gate.py            intent → guards → outbox in one transaction, per-account lock
├── worker.py          leased claims (SKIP LOCKED), fencing tokens, reconcile-before-resend
├── broker_client.py   five outcomes: accepted · duplicate · rejected · rate_limited · unknown
├── broker_sim.py      labelled broker simulator with fault injection
├── session.py         23/5 session engine (+ data/us_equity_calendar.json)
├── approvals.py       Ed25519 single-use approvals
├── fanout.py          co-invest fan-out
├── drafts.py          untrusted strategy-draft parser
├── receipts.py        append-only receipts (served by api.py)
├── chaos.py           chaos harness: kills, timeouts, 429 storms, negative control
├── redteam.py         hostile-draft red team
└── migrations/        numbered SQL, append-only triggers
tests/                 unit, property-based (Hypothesis), multi-process and chaos tests
scripts/               break_guards.py · check_claims.py
results/               the recorded runs behind every number in this README
redteam/corpus.json    29 hostile cases, 3 benign controls
infra/terraform/       AWS: ECS Fargate, ALB, RDS PostgreSQL, S3 Object Lock (validate only)
docs/decisions/        architecture decision records
```

## Design decisions

| # | Decision |
|---|---|
| [0001](docs/decisions/0001-guards-are-pure-and-fail-closed.md) | Guards are pure functions and fail closed |
| [0002](docs/decisions/0002-outbox-leases-and-reconcile-first.md) | Transactional outbox, leases, and "look it up before you send it again" |
| [0003](docs/decisions/0003-session-routing.md) | 23/5 sessions: one calendar rule, two routing modes, fail closed outside the calendar |
| [0004](docs/decisions/0004-approvals-are-signed-not-local.md) | Approvals are Ed25519-signed, single-use, expiring tokens bound to the order hash |
| [0005](docs/decisions/0005-fanout-one-order-per-follower.md) | Co-invest fan-out: deterministic copy ids, per-follower gating, per-broker workers |
| [0006](docs/decisions/0006-drafts-carry-no-authority.md) | A strategy draft from an LLM carries no authority; the gate assumes it is hostile |

Also: [`FOR_CONVICTION.md`](FOR_CONVICTION.md) maps the risks Conviction discloses (R1–R11) to code and tests, and
[`BUG_LOG.md`](BUG_LOG.md) records the bugs found during the build and how each was caught.

## Deployment

[`infra/terraform`](infra/terraform) describes an AWS deployment: ECS Fargate (API + workers), an internal ALB,
RDS PostgreSQL, S3 with Object Lock for receipts, and the API token in Secrets Manager. **It passes `terraform validate` in CI and has never been applied.** There is
no AWS account behind it and no real broker for the workers to talk to (`worker_count` defaults to 0).

## Limitations

Read these before trusting anything above.

- **Simulator only.** Real brokers differ in error codes, idempotency rules, overnight eligibility and venues.
- **Latency numbers are localhost**: the cost of this code's database writes and one local HTTP call, not a broker
  round trip.
- **Releasing queued orders needs a caller.** `gate.release_queued` gates them again at the open, but it needs a
  fresh account snapshot, so something must call it (a scheduler at 9:30). This build has the function and its
  tests, not the scheduler ([0003](docs/decisions/0003-session-routing.md)).
- **Fills are learned by polling.** Workers ask the broker about open orders while idle; a real deployment would
  also take the broker's fill stream. Until a fill is heard, the order keeps counting against the limits (the
  safe direction), and a fill heard within 2 s of a snapshot is counted twice for a moment, for clock skew.
- **The remaining exactly-once window:** a request delayed in the network longer than the 10 s lease could arrive
  after another worker reconciled and resent it. The broker's own `client_order_id` uniqueness is the backstop.
  The chaos runs switch that backstop off and still see 0 duplicates in the cases they produce
  ([0002](docs/decisions/0002-outbox-leases-and-reconcile-first.md)).
- **Not built:** futures and prediction-market calendars (those orders are blocked, not guessed); approval key
  storage, rotation and the email/SMS link; alerting on `unknown` orders; reconciling the account's positions with
  the broker's; options-specific rules; a live-model prompt-injection eval (the red team uses hand-written
  worst-case drafts, so it shows the gate holds, not how often a model is fooled).
- The append-only triggers stop the application's database user. A superuser can still drop them.

---

<sub>Built by Preetham Kukkadapu · [LinkedIn](https://www.linkedin.com/in/preetham-kukkadapu/) · [MIT License](LICENSE)</sub>
