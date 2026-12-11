"""HTTP client for the broker, with every outcome sorted into one of five kinds.

    accepted      the broker has the order (response body is the order)
    duplicate     the broker already had an order with this client_order_id: an earlier attempt got through
    rejected      the broker refused it for good (bad order, not allowed); do not resend
    rate_limited  429: not taken; wait at least retry_after_s, then the same request may be sent again
    unknown       timeout, connection error, 5xx or an unreadable answer: the order MAY be at the broker

"unknown" is the case that causes duplicated or missed orders (Form ADV risks R1/R2/R4). The worker never
resends after "unknown"; it reconciles with `lookup` first, because the broker is the system of record.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx


@dataclass(frozen=True)
class SubmitResult:
    kind: str
    order: dict = field(default_factory=dict)
    reason: str = ""
    retry_after_s: float = 0.0
    http_status: int | None = None


@dataclass(frozen=True)
class LookupResult:
    kind: str  # found | not_found | unknown
    order: dict = field(default_factory=dict)
    reason: str = ""


class BrokerClient:
    def __init__(self, base_url: str, timeout_s: float = 2.0):
        self.base_url = base_url.rstrip("/")
        self.http = httpx.Client(base_url=self.base_url, timeout=timeout_s)

    def close(self) -> None:
        self.http.close()

    def submit(self, order: dict) -> SubmitResult:
        try:
            r = self.http.post("/v2/orders", json=order)
        except httpx.HTTPError as e:  # timeout, refused, reset: we cannot know whether it arrived
            return SubmitResult("unknown", reason=f"{type(e).__name__}: {e}")
        try:
            body = r.json()
        except ValueError:
            return SubmitResult("unknown", reason="unreadable response body", http_status=r.status_code)
        if r.status_code == 200:
            return SubmitResult("accepted", order=body, http_status=200)
        if r.status_code == 422 and body.get("code") == "duplicate_client_order_id":
            return SubmitResult("duplicate", order=body.get("existing_order", {}), http_status=422)
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("Retry-After", "1"))
            except ValueError:
                wait = 1.0
            return SubmitResult("rate_limited", retry_after_s=max(wait, 0.001), http_status=429)
        if r.status_code in (400, 403, 422):
            return SubmitResult("rejected", reason=f"{body.get('code')}: {body.get('message', '')}",
                                http_status=r.status_code)
        return SubmitResult("unknown", reason=f"HTTP {r.status_code}", http_status=r.status_code)

    def lookup(self, client_order_id: str) -> LookupResult:
        try:
            r = self.http.get("/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        except httpx.HTTPError as e:
            return LookupResult("unknown", reason=f"{type(e).__name__}: {e}")
        if r.status_code == 200:
            return LookupResult("found", order=r.json())
        if r.status_code == 404:
            return LookupResult("not_found")
        return LookupResult("unknown", reason=f"HTTP {r.status_code}")
