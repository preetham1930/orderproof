-- 004: which broker an outbox row goes to. Workers claim only their own broker's rows, so one broker's
-- outage leaves the others' rows untouched (co-invest fan-out across brokers).
ALTER TABLE outbox ADD COLUMN broker text NOT NULL DEFAULT 'default';
DROP INDEX outbox_claimable;
CREATE INDEX outbox_claimable ON outbox (broker, created_at) WHERE state IN ('pending', 'unknown', 'sending');
