# 0004: Approvals are Ed25519-signed, single-use, expiring tokens bound to the order hash

Status: Accepted · Date: 2026-12-11 · Author: Preetham Kukkadapu

## Context
Conviction offers optional approval before each live trade, by email or text. An approval must mean "this
person approved this exact order, once, recently". In an earlier project of this kind (an approval CLI on the
same machine), any process with a shell could have approved its own change. That was documented as a limit,
but it was never fixed.

## Options
- Shared-secret HMAC tokens: simple, but anything that can check a token can also make one.
- Ed25519: the approval service signs with a private key; the order path verifies with the public key only.
- A database flag set by an approval endpoint: no proof of who approved, and replay is not handled.

## Decision
Ed25519. The token payload holds the intent id, the sha256 of the order's canonical content, the approver,
issue time, expiry and a random nonce. Redemption inserts the nonce under a primary key, in the same
transaction that re-runs the guards and queues the order, so a token works once. The approval satisfies only
`approval_required`. Every other guard runs again on the account and market at redemption time.

## Consequences
Changing any field of the order (quantity, price, symbol) after approval voids the token. Stated limits: key
storage, rotation and revocation are not built (the private key would live in a KMS or HSM). The approver's
identity is whatever the approval service puts in the token. The link delivery (email/SMS) is not built.

## How we'd know it's wrong
An order reaches the outbox with `require_approval` on and no row in `approval_redemptions`, or one nonce
appears against two orders.
