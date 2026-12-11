-- 005: the record is append-only. Rows can be added, never edited or deleted, even by the application's own
-- database user. (A superuser can still drop the triggers or the schema; a real deployment would also export
-- receipts to write-once storage such as S3 Object Lock. See infra/terraform.)

CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'append-only: % on % is not allowed', TG_OP, TG_TABLE_NAME;
END $$;

CREATE TRIGGER order_events_append_only BEFORE UPDATE OR DELETE ON order_events
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER order_events_no_truncate BEFORE TRUNCATE ON order_events
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE TRIGGER guard_decisions_append_only BEFORE UPDATE OR DELETE ON guard_decisions
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER guard_decisions_no_truncate BEFORE TRUNCATE ON guard_decisions
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
CREATE TRIGGER approval_redemptions_append_only BEFORE UPDATE OR DELETE ON approval_redemptions
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER approval_redemptions_no_truncate BEFORE TRUNCATE ON approval_redemptions
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();

-- order_intents: only `allowed` may change (false -> true, when an approval is redeemed).
CREATE FUNCTION intents_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'append-only: DELETE on order_intents is not allowed';
    END IF;
    IF NEW.intent_id IS DISTINCT FROM OLD.intent_id OR NEW.account_id IS DISTINCT FROM OLD.account_id
       OR NEW.payload IS DISTINCT FROM OLD.payload OR NEW.order_hash IS DISTINCT FROM OLD.order_hash
       OR NEW.created_at IS DISTINCT FROM OLD.created_at OR (OLD.allowed AND NOT NEW.allowed) THEN
        RAISE EXCEPTION 'append-only: only allowed (false to true) may change on order_intents';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER order_intents_append_only BEFORE UPDATE OR DELETE ON order_intents
    FOR EACH ROW EXECUTE FUNCTION intents_append_only();
CREATE TRIGGER order_intents_no_truncate BEFORE TRUNCATE ON order_intents
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_change();
