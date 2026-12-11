# PLAN

orderproof is the path between "the trading agent decided to trade" and "the broker got the order".
I built it on my own initiative from public information only (Conviction's website, FAQ, blog, 23/5 page
and Form ADV Part 2A brochure). Nobody at Conviction asked for it, and I have no inside knowledge.
The broker is a **labelled simulator** modelled on public broker API docs. Not production software.

Way of working, every milestone: tests first and shown failing, then code, then the diff and test output
reviewed, then a local commit. Design decisions are recorded in `docs/decisions/`.

| M | Scope | Status |
|---|---|---|
| M0 | Skeleton: package, Postgres in Docker, migration runner, CI workflow | done |
| M1 | Deterministic guardrails as pure functions, fail closed, property tests, guard-break script | done |
| M2 | Broker simulator (labelled): client order IDs, lookup, timeout-after-accept, 429, reject, partial fill | done (the simulator is test equipment and was written before its tests; the broker client was test-first) |
| M3 | Transactional outbox, multi-process workers (`FOR UPDATE SKIP LOCKED`), reconcile-before-resend | done |
| M4 | Chaos (hard kill mid-send, 429 storms) and measured throughput/latency | done |
| M5 | 23/5 session engine: overnight limit-only, 8–9 PM pause, 9 PM rollover, holidays, quote-age/spread guard | done |
| M6 | Signed approvals: single-use, expiring, bound to the order hash | done |
| M7 | Co-invest fan-out: proportional sizing, $1 minimum, micro futures, one order per follower | done |
| M8 | Untrusted-post red team: hostile drafts must still be blocked by the gate | done |
| M9 | Append-only order receipts, Terraform (validate only), README, FOR_CONVICTION | done (Terraform: validate only, never applied) |
| Review | Fixes from a review before applying: acked-but-unfilled orders keep counting, queued orders gated again at the open, co-invest exits sized on the follower's own position, broker stored on the intent, leader signal time on copies, worker error handling, receipt API token, internal ALB (see BUG_LOG) | done |
