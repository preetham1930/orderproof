"""SIMULATED broker. Not a real broker, not connected to any real broker or market.

Modelled on the shape of public broker order APIs (for example Alpaca's Orders API: a caller-chosen
`client_order_id` that must be unique, and lookup of an order by that id). It exists so the order path can
be tested against the failures that matter: a timeout *after* the broker accepted the order, rate limiting
(429 + Retry-After), rejects, partial fills, and duplicate submissions.

Run:  python -m orderproof.broker_sim --port 8765
Every response carries the header `X-Simulator: orderproof-broker-sim` and every order `"simulated": true`.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import time
from decimal import Decimal, InvalidOperation

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

SIM_HEADER = {"X-Simulator": "orderproof-broker-sim"}


class State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.orders: dict[str, dict] = {}  # broker order id -> order
        self.by_client_id: dict[str, list[str]] = {}  # client_order_id -> broker order ids
        self.seq = itertools.count(1)
        self.lock = asyncio.Lock()
        self.faults: dict = {
            "dedupe": True,  # reject a reused client_order_id (as real brokers do)
            "hold_after_accept_s": 0.0,  # accept + store, then wait before answering (client times out)
            "hold_after_accept_count": None,  # None = hold every accepted order; n = only the next n
            "rate_limit_per_s": 0,  # 0 = off; else a token bucket, excess gets 429 + Retry-After
            "reject_symbols": [],
            "partial_fill_ratio": None,  # e.g. "0.5": orders fill only this share
            "latency_ms": 0,
            "fail_5xx_next": 0,  # next N POSTs answer 503 without storing anything
            "rest_orders": False,  # accept limit orders as 'new' with nothing filled (a resting order)
            "ack_without_id": False,  # answer 200 with a body that has no order id (a malformed broker reply)
        }
        self.stats = {"post_requests": 0, "accepted": 0, "duplicates_rejected": 0, "rate_limited": 0,
                      "rejected": 0, "lookups": 0, "server_errors": 0}
        self.bucket_tokens = 0.0
        self.bucket_at = time.monotonic()


state = State()
app = FastAPI(title="orderproof broker SIMULATOR")


def reply(status: int, body: dict, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={**SIM_HEADER, **(headers or {})})


def _take_token() -> float | None:
    """Token bucket. Returns None if allowed, else seconds until a token is available."""
    rate = state.faults["rate_limit_per_s"]
    if not rate:
        return None
    now = time.monotonic()
    state.bucket_tokens = min(float(rate), state.bucket_tokens + (now - state.bucket_at) * rate)
    state.bucket_at = now
    if state.bucket_tokens >= 1:
        state.bucket_tokens -= 1
        return None
    return (1 - state.bucket_tokens) / rate


def _dec(x) -> Decimal | None:
    try:
        d = Decimal(str(x))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


@app.post("/v2/orders")
async def submit(request: Request):
    body = await request.json()
    f = state.faults
    if f["latency_ms"]:
        await asyncio.sleep(f["latency_ms"] / 1000)
    async with state.lock:
        state.stats["post_requests"] += 1
        if f["fail_5xx_next"] > 0:
            f["fail_5xx_next"] -= 1
            state.stats["server_errors"] += 1
            return reply(503, {"code": "unavailable", "message": "simulated outage"})
        wait = _take_token()
        if wait is not None:
            state.stats["rate_limited"] += 1
            return reply(429, {"code": "rate_limited"}, {"Retry-After": f"{wait:.3f}"})
        cid = body.get("client_order_id")
        if not isinstance(cid, str) or not cid or len(cid) > 128:
            return reply(422, {"code": "invalid", "message": "client_order_id required, max 128 chars"})
        if f["dedupe"] and cid in state.by_client_id:
            state.stats["duplicates_rejected"] += 1
            existing = state.orders[state.by_client_id[cid][0]]
            return reply(422, {"code": "duplicate_client_order_id", "existing_order": existing})
        qty = _dec(body.get("qty"))
        if qty is None or body.get("side") not in ("buy", "sell") or not body.get("symbol"):
            state.stats["rejected"] += 1
            return reply(422, {"code": "invalid", "message": "bad qty, side or symbol"})
        if body.get("session") == "overnight" and body.get("type") != "limit":
            state.stats["rejected"] += 1
            return reply(422, {"code": "invalid", "message": "overnight session accepts limit orders only"})
        if body["symbol"] in f["reject_symbols"]:
            state.stats["rejected"] += 1
            return reply(403, {"code": "rejected", "message": f"simulated reject for {body['symbol']}"})
        oid = f"sim-{next(state.seq):08d}"
        ratio = Decimal(f["partial_fill_ratio"]) if f["partial_fill_ratio"] else Decimal(1)
        if f["rest_orders"] and body.get("type") == "limit":
            ratio = Decimal(0)
        filled = (qty * ratio).quantize(Decimal("0.0001"))
        order = {
            "id": oid,
            "client_order_id": cid,
            "symbol": body["symbol"],
            "side": body["side"],
            "qty": str(qty),
            "type": body.get("type", "market"),
            "limit_price": body.get("limit_price"),
            "time_in_force": body.get("time_in_force", "day"),
            "filled_qty": str(filled),
            "status": "filled" if filled == qty else "new" if filled == 0 else "partially_filled",
            "created_at_monotonic": time.monotonic(),
            "simulated": True,
        }
        state.orders[oid] = order
        state.by_client_id.setdefault(cid, []).append(oid)
        state.stats["accepted"] += 1
        hold = f["hold_after_accept_s"]
        if hold and f["hold_after_accept_count"] is not None:
            if f["hold_after_accept_count"] > 0:
                f["hold_after_accept_count"] -= 1
            else:
                hold = 0
    if hold:
        await asyncio.sleep(hold)  # the order is already stored: the caller's timeout fires *after* acceptance
    if f["ack_without_id"]:
        return reply(200, {k: v for k, v in order.items() if k != "id"})
    return reply(200, order)


@app.post("/sim/orders/{client_order_id}/{action}")
async def change_order(client_order_id: str, action: str):
    """Test hook: fill or cancel a resting order later, as a real market would."""
    async with state.lock:
        ids = state.by_client_id.get(client_order_id)
        if not ids or action not in ("fill", "cancel"):
            return reply(404, {"code": "not_found"})
        order = state.orders[ids[0]]
        if action == "fill":
            order["filled_qty"], order["status"] = order["qty"], "filled"
        else:
            order["status"] = "canceled"
        return reply(200, order)


@app.get("/v2/orders:by_client_order_id")
async def by_client_order_id(client_order_id: str):
    async with state.lock:
        state.stats["lookups"] += 1
        ids = state.by_client_id.get(client_order_id)
        if not ids:
            return reply(404, {"code": "not_found"})
        return reply(200, state.orders[ids[0]])


@app.get("/v2/orders")
async def list_orders():
    async with state.lock:
        return reply(200, {"orders": list(state.orders.values())})


@app.get("/sim/health")
async def health():
    return reply(200, {"ok": True, "simulated": True})


@app.get("/sim/stats")
async def stats():
    async with state.lock:
        per_client = {cid: len(ids) for cid, ids in state.by_client_id.items()}
        return reply(200, {**state.stats, "distinct_client_order_ids": len(per_client),
                           "client_ids_with_more_than_one_order": sum(1 for n in per_client.values() if n > 1)})


@app.post("/sim/faults")
async def set_faults(request: Request):
    body = await request.json()
    async with state.lock:
        unknown = set(body) - set(state.faults)
        if unknown:
            return reply(400, {"code": "unknown_fault", "fields": sorted(unknown)})
        state.faults.update(body)
        if "rate_limit_per_s" in body:
            state.bucket_tokens = float(body["rate_limit_per_s"] or 0)
            state.bucket_at = time.monotonic()
        return reply(200, state.faults)


@app.post("/sim/reset")
async def reset():
    state.reset()
    return reply(200, {"ok": True})


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="orderproof broker SIMULATOR")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
