# For Aria and Tony: your disclosed risks, mapped to code and tests

The risks are paraphrased from your public Form ADV Part 2A brochure (29 Jul 2026). "Covered" means there is code
and a test that fails if the code is broken. It does not mean the risk is solved for a real broker.

| # | Risk, from your brochure | Where in orderproof | Test that proves it | Status |
|---|---|---|---|---|
| R1 | An order "missed, duplicated, delayed, or submitted with an incorrect symbol, side, quantity, price, or timing" | `guards.well_formed` (symbol, side, Decimal quantity and price shape), deterministic `client_order_id`, `IntentConflict` on changed content | `test_guards.py::test_well_formed_rejects`, `test_outbox.py::test_same_intent_id_with_different_content_is_refused` | Covered |
| R2 | The same failures in automated execution | Transactional outbox, leases, token fencing, reconcile-before-resend (`worker.py`) | `test_chaos.py` (hard kills, timeouts after acceptance, 429 storms), `test_workers_multiprocess.py`, negative control without the claim lock | Covered (simulator) |
| R3 | Guardrails configured wrong, failing to trigger, or unavailable | Pure guards, fail closed three ways; in-flight orders count, including orders the broker accepted but has not filled; per-account lock | `scripts/break_guards.py` (15 of 15 breaks caught), property tests with a coverage floor, `test_outbox.py::test_orders_in_flight_count_against_the_position_limit`, `test_outbox.py::test_an_accepted_but_unfilled_order_still_counts_against_the_limit` | Covered |
| R4 | Broker and API outages, rate limits, rejects | `broker_client` five outcome kinds; `Retry-After`; per-broker workers | `test_broker_client.py`, `test_fanout.py::test_one_brokers_outage_does_not_block_the_others`, chaos `storm` | Covered (simulator) |
| R5 | Stale or mistimed data | `signal_fresh`, quote age, future timestamps blocked | `test_guards.py` (signal age boundaries), `test_session.py::test_quote_older_than_max_age_is_blocked` | Covered |
| R6 | Price moves between signal and order | Spread and fat-finger checks at gate time; 23/5 routing; a queued order is gated again at the open on the account and quotes of the open (`gate.release_queued`) | `test_session.py::test_wide_overnight_spread_like_conviction_example_is_blocked`, `test_outbox.py::test_at_the_open_a_queued_order_is_cancelled_on_a_wide_quote`, `test_outbox.py::test_at_the_open_a_queued_order_is_cancelled_if_the_account_changed` | Covered in code; **the release needs a scheduler**, which is not built |
| R7 | Ambiguous plain-English instructions | Drafts must be explicit (one of qty/notional, typed fields); unknown fields reject the draft | `redteam` parser cases | **Partly**: no ambiguity detection or read-back to the user |
| R8 | Cybersecurity, including prompt injection | Drafts carry no authority; Ed25519 approvals the order path cannot forge | `test_redteam.py` (29 hostile cases), `test_approvals.py` (replay, tamper, expiry, wrong key) | Covered for the gate; **no live-model eval** |
| R9 | Backtesting bias (look-ahead, survivorship) | Not addressed | None | **Not covered** |
| R10 | Explaining every order | Append-only receipts; `GET /v1/orders/{id}/receipt` | `test_receipts.py` (content; UPDATE/DELETE/TRUNCATE refused) | Covered |
| R11 | Human oversight may miss errors | `fanout.status()`, `unknown` state never hidden, receipts | `test_fanout.py::test_status_report_shows_partial_failure_and_blocked_followers` | **Partly**: no alerting |

Also from your public pages: your FAQ's "deterministic guardrails" (R3), the 23/5 rules and the 1.8% AAPL overnight
example (`test_session.py`), Co-invest's proportional sizing, $1 minimum, micro futures and "sell half, you sell half
of yours" (`test_fanout.py::test_fan_out_reduces_each_followers_own_position`), and approve-by-email-or-text
(`test_approvals.py`, and `test_fanout.py::test_an_approved_copy_still_goes_to_the_followers_broker`).
