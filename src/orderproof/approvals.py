"""Signed per-trade approvals: single use, expiring, bound to one exact order.

Two roles, two keys:
- Approver (private Ed25519 key): lives in the approval service, the thing that sends the "approve this trade?"
  email or text and receives the click. It issues tokens.
- Verifier (public key only): lives in the order path. It can check a token but has no way to make one.

So an agent that drives the order path, or even has a shell on the machine running it, cannot approve its
own trade unless it can also read the approval service's private key. That is the difference from a local
approval CLI that any process on the machine can run.

A token is base64url(payload) "." base64url(signature). The payload names the intent, the sha256 of the
order's canonical content, the approver, issue and expiry times, and a random nonce. Redeeming a token
stores its nonce under a primary key, so it works once (see gate.submit_approved).
"""

from __future__ import annotations

import base64
import binascii
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

MAX_TOKEN_LEN = 2048
CLOCK_SKEW_S = 60


class ApprovalRejected(Exception):
    pass


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass(frozen=True)
class Claims:
    intent_id: str
    order_hash: str
    approver: str
    iat: int
    exp: int
    nonce: str


class Approver:
    def __init__(self, private_key: Ed25519PrivateKey):
        self._key = private_key

    def issue(self, intent_id: str, order_hash: str, approver: str, *, now: datetime, ttl: timedelta) -> str:
        iat = int(now.timestamp())
        payload = {"v": 1, "intent_id": intent_id, "order_hash": order_hash, "approver": approver,
                   "iat": iat, "exp": iat + int(ttl.total_seconds()), "nonce": secrets.token_urlsafe(16)}
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return _b64(raw) + "." + _b64(self._key.sign(raw))


class Verifier:
    def __init__(self, public_key: Ed25519PublicKey):
        self._public_key = public_key

    def verify(self, token: str, *, intent_id: str, order_hash: str, now: datetime) -> Claims:
        if not isinstance(token, str) or not 0 < len(token) <= MAX_TOKEN_LEN or token.count(".") != 1:
            raise ApprovalRejected("malformed token")
        p64, s64 = token.split(".")
        try:
            raw, sig = _b64d(p64), _b64d(s64)
        except (binascii.Error, ValueError) as e:
            raise ApprovalRejected("malformed token") from e
        try:
            self._public_key.verify(sig, raw)
        except InvalidSignature as e:
            raise ApprovalRejected("bad signature") from e
        try:
            d = json.loads(raw)
            claims = Claims(d["intent_id"], d["order_hash"], d["approver"], int(d["iat"]), int(d["exp"]), d["nonce"])
            if d.get("v") != 1:
                raise ValueError("version")
        except (ValueError, KeyError, TypeError) as e:
            raise ApprovalRejected("malformed payload") from e
        t = int(now.timestamp())
        if t > claims.exp:
            raise ApprovalRejected(f"expired {t - claims.exp} s ago")
        if claims.iat > t + CLOCK_SKEW_S:
            raise ApprovalRejected("issued in the future")
        if claims.intent_id != intent_id or claims.order_hash != order_hash:
            raise ApprovalRejected("token is for a different order")
        return claims
