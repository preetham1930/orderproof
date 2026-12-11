"""Per-trade approval ("approve by email or text"): a signed, single-use, expiring token bound to the exact order.

The order path holds only the PUBLIC key. It can check an approval but cannot make one, so an agent that
controls the order path (or has a shell on its machine) still cannot approve its own trade.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from orderproof import approvals, gate
from tests.factories import NOW, account, ctx, intent, policy

pytestmark = pytest.mark.db

KEY = Ed25519PrivateKey.generate()
APPROVER = approvals.Approver(KEY)  # lives in the approval service, never in the order path
VERIFIER = approvals.Verifier(KEY.public_key())

P = policy(require_approval=True)


def pending(conn, i=None):
    """Submit an order that needs approval. It is recorded and blocked until approved."""
    i = i or intent()
    result = gate.submit_intent(conn, i, account(), P, ctx())
    assert result.blocked_by == ["approval_required"]
    return i


def token_for(i, ttl=timedelta(minutes=10), approver="preetham@phone", now=NOW):
    return APPROVER.issue(i.intent_id, gate.order_hash(i), approver, now=now, ttl=ttl)


def approve(conn, i, token, a=None, c=None):
    return gate.submit_approved(conn, i, token, VERIFIER, a or account(), P, c or ctx())


def outbox_rows(conn):
    return conn.execute("SELECT count(*) FROM outbox").fetchone()[0]


def test_valid_approval_queues_the_order(conn):
    i = pending(conn)
    r = approve(conn, i, token_for(i))
    assert r.allowed
    assert outbox_rows(conn) == 1


def test_the_same_token_cannot_be_used_twice(conn):
    i = pending(conn)
    t = token_for(i)
    assert approve(conn, i, t).allowed
    with pytest.raises(approvals.ApprovalRejected, match="already used"):
        approve(conn, i, t)
    assert outbox_rows(conn) == 1


def test_a_token_for_one_order_does_not_approve_another(conn):
    a, b = pending(conn, intent(intent_id="i-a")), pending(conn, intent(intent_id="i-b"))
    with pytest.raises(approvals.ApprovalRejected, match="different order"):
        approve(conn, b, token_for(a))


def test_changing_the_order_after_approval_voids_the_token(conn):
    i = pending(conn)
    t = token_for(i)
    bigger = replace(i, qty=D("4"))  # same intent_id, different content
    with pytest.raises(approvals.ApprovalRejected):
        approve(conn, bigger, t)
    assert outbox_rows(conn) == 0


def test_tampered_token_fails_the_signature_check(conn):
    i = pending(conn)
    payload, sig = token_for(i).split(".")
    forged = approvals._b64(approvals._b64d(payload).replace(b'"exp":', b'"exp":9')) + "." + sig
    with pytest.raises(approvals.ApprovalRejected, match="signature"):
        approve(conn, i, forged)


def test_expired_token_is_refused(conn):
    i = pending(conn)
    t = token_for(i, ttl=timedelta(minutes=10), now=NOW - timedelta(minutes=11))
    with pytest.raises(approvals.ApprovalRejected, match="expired"):
        approve(conn, i, t)


def test_token_signed_with_another_key_is_refused(conn):
    i = pending(conn)
    other = approvals.Approver(Ed25519PrivateKey.generate())
    t = other.issue(i.intent_id, gate.order_hash(i), "mallory", now=NOW, ttl=timedelta(minutes=10))
    with pytest.raises(approvals.ApprovalRejected, match="signature"):
        approve(conn, i, t)


def test_approval_does_not_bypass_the_other_guards(conn):
    """Approved at 10:00, but by the time it is redeemed the account has hit its stop: still blocked."""
    i = pending(conn)
    r = approve(conn, i, token_for(i), a=account(equity=D("4000")))
    assert not r.allowed and "account_stop" in r.blocked_by
    assert outbox_rows(conn) == 0


def test_approving_an_order_that_was_never_submitted_is_refused(conn):
    i = intent(intent_id="never-seen")
    with pytest.raises(approvals.ApprovalRejected, match="unknown"):
        approve(conn, i, token_for(i))


def test_the_verifier_cannot_issue_tokens():
    assert not hasattr(VERIFIER, "issue")
    assert not hasattr(VERIFIER, "_key")  # holds a public key only


def test_garbage_token_is_refused(conn):
    i = pending(conn)
    for bad in ["", "abc", "a.b.c", "....", "x" * 5000]:
        with pytest.raises(approvals.ApprovalRejected):
            approve(conn, i, bad)
