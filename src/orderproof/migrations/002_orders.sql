-- 002: the order path. One intent, its guard decisions, at most one outbox row, and an event trail.

CREATE TABLE order_intents (
    intent_id   text PRIMARY KEY,
    account_id  text NOT NULL,
    payload     jsonb NOT NULL,             -- the order as the agent proposed it
    order_hash  text NOT NULL,              -- sha256 of the canonical payload; approvals bind to this (M6)
    allowed     boolean NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE guard_decisions (
    intent_id text NOT NULL REFERENCES order_intents (intent_id),
    seq       int  NOT NULL,
    guard     text NOT NULL,
    ok        boolean NOT NULL,
    reason    text NOT NULL,
    PRIMARY KEY (intent_id, seq)
);

-- Only allowed intents get an outbox row. The row is written in the same transaction as the intent,
-- so "gate said yes" and "will be sent" can never disagree.
CREATE TABLE outbox (
    intent_id        text PRIMARY KEY REFERENCES order_intents (intent_id),
    client_order_id  text NOT NULL UNIQUE,   -- deterministic from intent_id; the broker dedupes on it
    broker_request   jsonb NOT NULL,
    state            text NOT NULL CHECK (state IN ('pending', 'sending', 'unknown', 'acked', 'rejected')),
    attempts         int  NOT NULL DEFAULT 0,
    not_before       timestamptz NOT NULL DEFAULT now(),
    lease_owner      text,
    lease_until      timestamptz,
    broker_order_id  text,
    broker_status    text,
    last_error       text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (state <> 'sending' OR (lease_owner IS NOT NULL AND lease_until IS NOT NULL)),
    CHECK (state <> 'acked' OR broker_order_id IS NOT NULL)
);

-- Claimable rows: ready to send, waiting for reconciliation, or abandoned by a dead worker.
CREATE INDEX outbox_claimable ON outbox (created_at) WHERE state IN ('pending', 'unknown', 'sending');

CREATE TABLE order_events (
    id         bigserial PRIMARY KEY,
    intent_id  text NOT NULL REFERENCES order_intents (intent_id),
    at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor      text NOT NULL,               -- 'gate' or a worker id
    event      text NOT NULL,
    detail     jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX order_events_intent ON order_events (intent_id, id);
