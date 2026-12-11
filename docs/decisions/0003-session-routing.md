# 0003: 23/5 sessions: one calendar rule, two routing modes, and fail closed outside the calendar

Status: Accepted · Date: 2026-12-11 · Author: Preetham Kukkadapu

## Context
US stocks went 23/5 on 6 Dec 2026. Conviction's public page says that overnight only limit orders are
accepted (no market, no stop), options don't trade, the trading date rolls at 9 PM, spreads are wide (their
AAPL example: $348.60 / $355.00, about 1.8%), and that today an order firing outside regular hours "trades at
the next regular open". NYSE's calendar adds the holiday behaviour of the overnight session.

## Options
- Hard-code a table of session start/end times per date.
- One rule: an overnight session belongs to the next trading date and exists only if that date trades. Plus
  a holiday list and early closes, from the exchange's public page, in a data file with its source.

## Decision
The one-rule approach. It reproduces every NYSE footnote for 2026–27 that I checked (no session the evening
before a holiday, resumes the evening of the holiday, Good Friday 2027 resumes on Sunday) and the tests pin
those dates. Two modes: `queue_for_open` (Conviction's described behaviour) and `extended` (trade in the open
session; limit orders only outside regular hours). Crypto routes 24x7. Futures and prediction markets have
no modelled calendar, so they are blocked rather than guessed. A date outside the data file raises, and the
guard turns that into a block.

The spread and fat-finger check applies only when the order will trade now. A queued order is sent at the
open, where the overnight spread says nothing.

## Consequences
**Stated limit (fixed, see the amendment below):** a queued order was not re-priced or re-checked against the opening quote. A real system
should re-run the money and quote checks at send time. The calendar must be extended every year, and an
expired file blocks all equity orders, loudly rather than silently. Per-broker differences (which stocks
are eligible overnight, which venue) are not modelled.

## How we'd know it's wrong
An exchange notice that contradicts the one rule, or a broker that accepts a different order type overnight.

## Amended 2026-12-11, after review
The stated limit above is fixed. An order routed to a later session is stored as `queued`, which no worker
claims. At the open, `gate.release_queued` gates it again on the account and the quotes of the open: every guard
runs (a new round on its receipt), except that signal freshness counts as already checked (it was, when the order
was queued) and an approval redeemed earlier still counts. Allowed: it becomes `pending` with the session that is
open now. Blocked: `cancelled`, with the reasons. Queued orders count against the limits while they wait.
**Still not built:** the scheduler that calls the release at 9:30 with a fresh account snapshot.
