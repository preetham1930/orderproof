# 0006: A strategy draft from an LLM carries no authority; the gate assumes it is hostile

Status: Accepted · Date: 2026-12-11 · Author: Preetham Kukkadapu

## Context
Form ADV risk R8 names prompt injection. Conviction's tag-on-X feature feeds public posts to a model that
drafts strategies. A tag never places a trade by itself, but a deployed strategy's drafts become orders.

## Decision
- The parser accepts only what to trade: symbol, side, qty or notional, order type, prices, and a free-text
  rationale. Any other field (an account, a limit, an approval, a sector, a token) rejects the whole draft.
- Asset class and sector come from trusted reference data. The account comes from the session, limits from
  the stored policy, approval only from a signed token (0004), and the signal time from the post's publish time.
- The parser checks shape only. Malformed symbols, NaN, negative or huge quantities, look-alike Unicode
  letters and injection strings are left for the gate to block, so the red team tests the gate, not the parser.
- Red-team finding, fixed: splitting a large order into small ones passed every per-order limit. In-flight
  orders now count against the limits, under a per-account lock.

## Consequences
The red team uses hand-written hostile drafts, not a live model. That tests the worst case for the gate,
but **it does not measure how often a real model is fooled**. That would need a live-model eval: post → draft
→ gate, with the fooled-rate reported separately from the blocked-rate.

## How we'd know it's wrong
A draft field that changes anything other than what is traded, or a hostile case that gets an order into the
outbox beyond the user's limits.
