-- 006: three gaps found in a review before applying.
--
-- 1. Exposure. An order the broker accepted is not the same as an order that filled: a resting limit order is
--    accepted, open, and in nobody's position yet. The outbox now keeps what the broker last said about the
--    order (status, filled quantity, and when we heard it), so the gate can count what is still open and what
--    filled after the account snapshot was taken.
-- 2. Queued orders. An order gated outside regular hours waits as 'queued'. Workers never claim 'queued' rows:
--    a release step re-runs the guards at the open, on the account and market as they are then, and moves the
--    row to 'pending' or to 'cancelled'.
-- 3. Broker. The broker an order goes to is part of the intent, stored once at first submit, so a later step
--    (redeeming an approval, releasing a queued order) can't route it somewhere else.

ALTER TABLE outbox ADD COLUMN broker_filled_qty numeric;
ALTER TABLE outbox ADD COLUMN broker_status_at timestamptz;

ALTER TABLE outbox DROP CONSTRAINT outbox_state_check;
ALTER TABLE outbox ADD CONSTRAINT outbox_state_check
    CHECK (state IN ('queued', 'pending', 'sending', 'unknown', 'acked', 'rejected', 'cancelled'));

ALTER TABLE order_intents ADD COLUMN broker text NOT NULL DEFAULT 'default';

-- order_intents stays append-only: `broker` is fixed once written, like the payload.
CREATE OR REPLACE FUNCTION intents_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'append-only: DELETE on order_intents is not allowed';
    END IF;
    IF NEW.intent_id IS DISTINCT FROM OLD.intent_id OR NEW.account_id IS DISTINCT FROM OLD.account_id
       OR NEW.payload IS DISTINCT FROM OLD.payload OR NEW.order_hash IS DISTINCT FROM OLD.order_hash
       OR NEW.created_at IS DISTINCT FROM OLD.created_at OR NEW.broker IS DISTINCT FROM OLD.broker
       OR (OLD.allowed AND NOT NEW.allowed) THEN
        RAISE EXCEPTION 'append-only: only allowed (false to true) may change on order_intents';
    END IF;
    RETURN NEW;
END $$;

CREATE INDEX outbox_queued ON outbox (not_before) WHERE state = 'queued';
