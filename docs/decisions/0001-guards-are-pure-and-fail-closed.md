# 0001: Guards are pure functions and fail closed

Status: Accepted · Date: 2026-12-11 · Author: Preetham Kukkadapu

## Context
Conviction's FAQ promises that "every order an agent proposes passes through deterministic guardrails". Their
Form ADV brochure lists the opposite risk (R3): guardrails that are "configured incorrectly, fail to trigger,
trigger late, or be unavailable". A guard that reads the clock, a database or a model can't be called
deterministic, and a guard that errors out must not turn into a silent "yes".

## Options
- Guards as methods on a service that fetches what it needs (positions, quotes) itself.
- Guards as pure functions of (order, account snapshot, policy, market context); the caller gathers the data.

## Decision
Pure functions. The caller builds one snapshot; every guard sees the same snapshot. Three fail-closed rules:
missing data blocks; an exception blocks; and an order is allowed only if every registered guard ran and
said yes (an empty registry allows nothing). All money is `Decimal`; a float quantity or price is rejected.
Money checks use the price the order could actually trade at: the limit price, else the stop price, else
the ask for a buy and the bid for a sell. Daily-loss and position limits block new risk but let a position
be reduced; the account stop blocks everything, sells included, until a human resets it.

## Consequences
Guards are cheap to test exhaustively (property tests run thousands of cases in seconds). The snapshot can
go stale between gate and send; that is handled at send time (quote age and session rules in M5), not by
making guards do I/O. Blocking a sell at the account stop is a choice a user might dislike; it is the
conservative reading of "stop for the whole account".

## How we'd know it's wrong
A guard needs data that only exists at send time, or users need "reduce only" at the account stop.
