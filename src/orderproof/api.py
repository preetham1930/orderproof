"""Small read-only HTTP API (FastAPI): health and order receipts. This is what the ECS service in
infra/terraform runs. Orders are not placed through it in this build; see README "Limitations".

Receipts hold account ids and orders, so reading one needs a bearer token (ORDERPROOF_API_TOKEN). With no token
configured the receipt endpoint refuses every request (503) rather than serving receipts to anyone.
`/healthz` is open: the load balancer's health check has no token.

    ORDERPROOF_DB_URL=postgresql://... ORDERPROOF_API_TOKEN=... uvicorn orderproof.api:app
"""

from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from psycopg_pool import ConnectionPool

from . import receipts


@asynccontextmanager
async def lifespan(app: FastAPI):
    url = os.environ.get("ORDERPROOF_DB_URL", "postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof")
    app.state.pool = ConnectionPool(url, min_size=1, max_size=5, open=True)
    yield
    app.state.pool.close()


app = FastAPI(title="orderproof", lifespan=lifespan)


def require_token(authorization: str | None = Header(default=None)) -> None:
    expected = os.environ.get("ORDERPROOF_API_TOKEN", "")
    if not expected:
        raise HTTPException(503, "receipt API is not configured with a token")
    scheme, _, given = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "missing or wrong bearer token", headers={"WWW-Authenticate": "Bearer"})


@app.get("/healthz")
def healthz():
    with app.state.pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/v1/orders/{intent_id}/receipt", dependencies=[Depends(require_token)])
def get_receipt(intent_id: str):
    with app.state.pool.connection() as conn:
        r = receipts.receipt(conn, intent_id)
    if r is None:
        raise HTTPException(404, f"no order {intent_id}")
    return r
