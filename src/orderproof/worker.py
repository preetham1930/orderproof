"""Outbox worker. Run several as separate OS processes:

    python -m orderproof.worker --db postgresql://... --broker http://127.0.0.1:8765 --id w1

One step = claim one row, (reconcile if an earlier attempt may have reached the broker), send, record.

Rules, in plain words:
1. Claiming is `FOR UPDATE SKIP LOCKED`: two workers never claim the same row; a busy row is skipped,
   not waited on. The claim commits at once and gives the row a lease (a deadline) and a fresh token.
2. If the row was 'unknown', or was 'sending' under a worker whose lease ran out (it crashed or hung),
   the order may already be at the broker. Look it up by client_order_id first. Found: record it, done.
   Not found: send. Lookup failed: stay 'unknown' and try later. Never guess.
3. Every write after the claim is fenced on the lease token. A worker that lost its lease (another
   worker took over) has its late write ignored and logged as 'stale_write_ignored'.
4. Leases (default 10 s) are much longer than the HTTP timeout (default 2 s), so a live worker finishes
   or times out long before anyone else may take over. The broker's own client_order_id uniqueness is
   the last line of defence for the rest (see docs/decisions/0002).
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import psycopg
from psycopg.types.json import Jsonb

from .broker_client import BrokerClient

# Broker statuses after which an order can't change any more (kept in step with gate.DONE_STATUSES).
DONE_STATUSES = ("filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced")


def _qty(x) -> Decimal | None:
    try:
        return None if x is None else Decimal(str(x))
    except InvalidOperation:
        return None

CLAIM_SQL = """
WITH c AS (
    SELECT intent_id, state AS prev_state
    FROM outbox
    WHERE broker = %(broker)s
      AND ((state IN ('pending', 'unknown') AND not_before <= now())
           OR (state = 'sending' AND lease_until < now()))
    ORDER BY created_at
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE outbox o
SET state = 'sending', lease_owner = %(token)s, lease_until = now() + make_interval(secs => %(lease)s),
    attempts = o.attempts + 1, updated_at = now()
FROM c
WHERE o.intent_id = c.intent_id
RETURNING o.intent_id, o.client_order_id, o.broker_request, c.prev_state, o.attempts
"""


@dataclass(frozen=True)
class Claimed:
    intent_id: str
    client_order_id: str
    broker_request: dict
    prev_state: str
    attempts: int
    token: str


def _event(conn, intent_id: str, actor: str, event: str, detail: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO order_events (intent_id, actor, event, detail) VALUES (%s, %s, %s, %s)",
        (intent_id, actor, event, Jsonb(detail or {})),
    )


def claim_one(conn: psycopg.Connection, wid: str, lease_s: float, broker: str = "default") -> Claimed | None:
    token = f"{wid}:{uuid.uuid4().hex[:12]}"
    with conn.transaction():
        r = conn.execute(CLAIM_SQL, {"token": token, "lease": lease_s, "broker": broker}).fetchone()
        if r is None:
            return None
        c = Claimed(r[0], r[1], r[2], r[3], r[4], token)
        _event(conn, c.intent_id, wid, "claimed", {"prev_state": c.prev_state, "attempt": c.attempts})
    return c


def _still_mine(conn, c: Claimed) -> bool:
    return conn.execute(
        "SELECT 1 FROM outbox WHERE intent_id = %s AND state = 'sending' AND lease_owner = %s AND lease_until > now()",
        (c.intent_id, c.token),
    ).fetchone() is not None


def _finish(conn, c: Claimed, wid: str, state: str, events: list[tuple[str, dict]], *, delay_s: float = 0,
            broker_order: dict | None = None, error: str | None = None) -> bool:
    order = broker_order or {}
    with conn.transaction():
        cur = conn.execute(
            """UPDATE outbox SET state = %s, lease_owner = NULL, lease_until = NULL,
                   not_before = now() + make_interval(secs => %s),
                   broker_order_id = COALESCE(%s, broker_order_id), broker_status = COALESCE(%s, broker_status),
                   broker_filled_qty = COALESCE(%s, broker_filled_qty),
                   broker_status_at = CASE WHEN %s::text IS NULL THEN broker_status_at ELSE now() END,
                   last_error = %s, updated_at = now()
               WHERE intent_id = %s AND state = 'sending' AND lease_owner = %s""",
            (state, delay_s, order.get("id"), order.get("status"), _qty(order.get("filled_qty")), order.get("status"),
             error, c.intent_id, c.token),
        )
        if cur.rowcount == 0:
            _event(conn, c.intent_id, wid, "stale_write_ignored",
                   {"would_have_set": state, "events": [e for e, _ in events]})
            return False
        for name, detail in events:
            _event(conn, c.intent_id, wid, name, detail)
        _event(conn, c.intent_id, wid, state, {"broker_order_id": order.get("id"), "error": error})
    return True


def backoff_s(attempts: int) -> float:
    return min(0.5 * 2 ** max(attempts - 1, 0), 5.0)


def process(conn: psycopg.Connection, c: Claimed, broker: BrokerClient, wid: str) -> bool:
    events: list[tuple[str, dict]] = []
    if c.prev_state in ("unknown", "sending"):
        lk = broker.lookup(c.client_order_id)
        if lk.kind == "found" and not lk.order.get("id"):
            return _finish(conn, c, wid, "unknown", [("reconcile_unknown", {"reason": "lookup reply has no order id"})],
                           delay_s=backoff_s(c.attempts), error="lookup reply has no order id")
        if lk.kind == "found":
            return _finish(conn, c, wid, "acked", [("reconciled_found", {})], broker_order=lk.order)
        if lk.kind == "unknown":
            return _finish(conn, c, wid, "unknown", [("reconcile_unknown", {"reason": lk.reason})],
                           delay_s=backoff_s(c.attempts), error=lk.reason)
        events.append(("reconciled_not_found", {}))

    if not _still_mine(conn, c):  # lost the lease while we were away: do not send
        with conn.transaction():
            _event(conn, c.intent_id, wid, "stale_write_ignored", {"would_have": "sent"})
        return False

    r = broker.submit(c.broker_request)
    events.append(("sent", {"http_status": r.http_status, "result": r.kind}))
    if r.kind in ("accepted", "duplicate") and not r.order.get("id"):
        # The broker says it has the order but didn't say which one. Don't guess: look it up next time.
        events.append(("ack_without_order_id", {"result": r.kind}))
        return _finish(conn, c, wid, "unknown", events, delay_s=backoff_s(c.attempts),
                       error=f"{r.kind} reply has no order id")
    if r.kind == "accepted":
        return _finish(conn, c, wid, "acked", events, broker_order=r.order)
    if r.kind == "duplicate":
        events.append(("duplicate_at_broker", {}))
        return _finish(conn, c, wid, "acked", events, broker_order=r.order)
    if r.kind == "rejected":
        return _finish(conn, c, wid, "rejected", events, error=r.reason)
    if r.kind == "rate_limited":
        events.append(("rate_limited", {"retry_after_s": r.retry_after_s}))
        return _finish(conn, c, wid, "pending", events, delay_s=r.retry_after_s)
    return _finish(conn, c, wid, "unknown", events, delay_s=backoff_s(c.attempts), error=r.reason)


REFRESH_SQL = """
SELECT intent_id, client_order_id FROM outbox
WHERE broker = %(broker)s AND state = 'acked'
  AND (broker_status IS NULL OR NOT (broker_status = ANY(%(done)s)))
ORDER BY broker_status_at NULLS FIRST
LIMIT %(limit)s
"""


def refresh_status(conn: psycopg.Connection, broker: BrokerClient, wid: str, broker_name: str = "default",
                   limit: int = 50) -> int:
    """Ask the broker about acked orders that may still be open (a resting limit order, a partial fill), and
    record what it says: status, filled quantity, when we heard it. The gate counts an open order against the
    limits until the broker says it is done, so this is what lets a filled or cancelled order stop counting.
    A lookup that fails changes nothing. Returns the number of orders whose status changed."""
    changed = 0
    rows = conn.execute(REFRESH_SQL, {"broker": broker_name, "done": list(DONE_STATUSES), "limit": limit}).fetchall()
    for intent_id, cid in rows:
        lk = broker.lookup(cid)
        if lk.kind != "found":
            continue
        status, filled = lk.order.get("status"), _qty(lk.order.get("filled_qty"))
        with conn.transaction():
            cur = conn.execute(
                """UPDATE outbox SET broker_status = %s, broker_filled_qty = %s, broker_status_at = now(),
                       updated_at = now()
                   WHERE intent_id = %s AND state = 'acked'
                     AND (broker_status IS DISTINCT FROM %s OR broker_filled_qty IS DISTINCT FROM %s)""",
                (status, filled, intent_id, status, filled),
            )
            if cur.rowcount:
                _event(conn, intent_id, wid, "broker_status", {"status": status, "filled_qty": str(filled)})
                changed += 1
    return changed


def run(db_url: str, broker_url: str, wid: str, lease_s: float = 10, timeout_s: float = 2.0,
        idle_exit_s: float | None = None, poll_s: float = 0.02, broker_name: str = "default",
        refresh_every_s: float = 5.0) -> int:
    """Loop until killed (or idle for idle_exit_s). Returns the number of rows processed.

    An error in one step (a dropped database connection, a broker reply nobody expected) is logged and the loop
    carries on after a pause, reconnecting if needed. The row it was working on keeps its lease, so after the
    lease runs out it is reconciled like any abandoned send. While idle, the worker refreshes the status of
    acked orders that may still be open, at most every `refresh_every_s` seconds."""
    done = 0
    idle_since = None
    last_refresh = 0.0
    errors = 0
    broker = BrokerClient(broker_url, timeout_s=timeout_s)
    conn = None
    try:
        while True:
            try:
                if conn is None or conn.closed:
                    conn = psycopg.connect(db_url, autocommit=True)
                c = claim_one(conn, wid, lease_s, broker_name)
                if c is None:
                    if refresh_every_s and time.monotonic() - last_refresh >= refresh_every_s:
                        last_refresh = time.monotonic()
                        refresh_status(conn, broker, wid, broker_name)
                    if idle_exit_s is not None:
                        idle_since = idle_since or time.monotonic()
                        if time.monotonic() - idle_since >= idle_exit_s:
                            return done
                    time.sleep(poll_s)
                    continue
                idle_since = None
                process(conn, c, broker, wid)
                done += 1
                errors = 0
            except Exception as e:  # noqa: BLE001 - one bad step must not take the worker down
                errors += 1
                print(f"{wid}: step failed ({type(e).__name__}: {e}); retrying", file=sys.stderr, flush=True)
                if isinstance(e, psycopg.OperationalError) and conn is not None:
                    conn.close()
                time.sleep(min(0.1 * 2 ** min(errors, 6), 5.0))
    finally:
        if conn is not None:
            conn.close()
        broker.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="orderproof outbox worker")
    ap.add_argument("--db", required=True)
    ap.add_argument("--broker", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--lease", type=float, default=10)
    ap.add_argument("--timeout", type=float, default=2.0)
    ap.add_argument("--idle-exit", type=float, default=None)
    ap.add_argument("--broker-name", default="default", help="claim only outbox rows routed to this broker")
    a = ap.parse_args()
    n = run(a.db, a.broker, a.id, a.lease, a.timeout, a.idle_exit, broker_name=a.broker_name)
    print(f"{a.id} processed {n}")


if __name__ == "__main__":
    main()
