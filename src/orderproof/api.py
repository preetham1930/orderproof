"""Small read-only HTTP API (FastAPI): health and order receipts. This is what the ECS service in
infra/terraform runs. Orders are not placed through it in this build; see README "Limits".

    ORDERPROOF_DB_URL=postgresql://... uvicorn orderproof.api:app
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from psycopg_pool import ConnectionPool

from . import receipts


@asynccontextmanager
async def lifespan(app: FastAPI):
    url = os.environ.get("ORDERPROOF_DB_URL", "postgresql://orderproof:orderproof@127.0.0.1:55432/orderproof")
    app.state.pool = ConnectionPool(url, min_size=1, max_size=5, open=True)
    yield
    app.state.pool.close()


app = FastAPI(title="orderproof", lifespan=lifespan)


@app.get("/healthz")
def healthz():
    with app.state.pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/v1/orders/{intent_id}/receipt")
def get_receipt(intent_id: str):
    with app.state.pool.connection() as conn:
        r = receipts.receipt(conn, intent_id)
    if r is None:
        raise HTTPException(404, f"no order {intent_id}")
    return r
