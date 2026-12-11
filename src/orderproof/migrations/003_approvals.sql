-- 003: approvals. An intent can be gated more than once (first without approval, then with it), so guard
-- decisions get a round number. A redeemed token's nonce is stored once: that is what makes it single use.

ALTER TABLE guard_decisions ADD COLUMN round int NOT NULL DEFAULT 1;
ALTER TABLE guard_decisions DROP CONSTRAINT guard_decisions_pkey;
ALTER TABLE guard_decisions ADD PRIMARY KEY (intent_id, round, seq);

CREATE TABLE approval_redemptions (
    nonce        text PRIMARY KEY,
    intent_id    text NOT NULL REFERENCES order_intents (intent_id),
    order_hash   text NOT NULL,
    approver     text NOT NULL,
    redeemed_at  timestamptz NOT NULL DEFAULT now()
);
