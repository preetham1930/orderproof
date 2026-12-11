# 0005: Co-invest fan-out: deterministic copy ids, per-follower gating, per-broker workers

Status: Proposed · Date: 2026-12-11 · Author: Preetham Kukkadapu

## Context
Conviction's Co-invest copies a trader's strategy into followers' accounts: copies are sized proportionally,
anything under $1 is placed as $1, and futures copies become micro contracts. One signal becomes N broker
calls across different brokers. Some will time out or fail, and each follower must get exactly one order.

## Decision
- Copy id = `<signal_id>:<follower_id>`. A re-run of the fan-out is a no-op through the gate's idempotent insert.
- Each copy is gated with the follower's own account and policy. One follower's block does not stop the others.
- The follower's broker is written on the outbox row in the gate's transaction. Workers claim one broker's
  rows only, so an outage at one broker leaves the other followers' orders moving.
- Sizes round down, never up, except the $1 minimum. A future with no known micro, or a share under one
  micro, is skipped with a reason, not guessed.

## Consequences
`fanout.status()` shows each follower's state (acked / pending / unknown / blocked with reasons). Stated
limits: there is no futures session calendar, so the gate currently blocks future copies even when they are
sized correctly (sizing is tested on its own). Sells are not sized against the follower's own holdings, and
a follower with no position is blocked by `no_shorting`.

## How we'd know it's wrong
Two outbox rows for one `<signal_id>:<follower_id>`, or a stalled broker delaying another broker's followers.
