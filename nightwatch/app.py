"""HTTP layer.  Run with a SINGLE worker process: nights live in memory.

    uvicorn nightwatch.app:app --host 0.0.0.0 --port $PORT --workers 1
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .env import load_env

load_env()

from .service import NightWatch  # noqa: E402  (env must be loaded first)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

engine: NightWatch | None = None


async def _keep_awake(url: str, every_s: float) -> None:
    """Free hosting plans put an idle service to sleep (losing in-memory nights and
    adding a cold start).  Ping our own public /health through the load balancer."""
    log = logging.getLogger("nightwatch.keepalive")
    async with httpx.AsyncClient(timeout=20) as http:
        while True:
            await asyncio.sleep(every_s)
            try:
                await http.get(url.rstrip("/") + "/health")
            except Exception as e:  # noqa: BLE001 - best effort only
                log.warning("keep-alive ping failed: %s", e)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global engine
    engine = NightWatch()
    await engine.recover()  # no-op unless NW_JOURNAL_PATH is set
    # Render sets RENDER_EXTERNAL_URL; NW_KEEPALIVE_URL overrides; NW_KEEPALIVE_S=0 disables
    url = os.getenv("NW_KEEPALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL")
    every = float(os.getenv("NW_KEEPALIVE_S", "240"))
    pinger = asyncio.create_task(_keep_awake(url, every)) if url and every > 0 else None
    try:
        yield
    finally:
        if pinger:
            pinger.cancel()
        engine.journal.close()
        await engine.compiler.aclose()


app = FastAPI(
    title="Night Watch",
    version="1.0.0",
    lifespan=lifespan,
    description="Real-time fraud decisions for Byte City Bank. Try it here: send the "
                "**1. SESSION_START** example to `/decide`, then **2. TRANSFER under 50000** and "
                "**3. TRANSFER at 50000**. Use a new `session_id` to start a fresh night.",
)

_CUSTOMER = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
             "home_geo": "Rajshahi", "account_age_days": 1460, "last_active_days": 1}


def _transfer(seq: int, amount: int, minute: int) -> dict:
    ts = f"2026-12-10T22:{minute:02d}:00+06:00"
    return {"session_id": "S-DOCS-1", "seq": seq, "received_at": ts, "ts": ts, "type": "TRANSFER",
            "customer": _CUSTOMER, "account_id": "A-1", "amount": amount, "rail": "NPSB",
            "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-100", "bank": "Other Bank", "name": "Test Payee",
                             "first_seen": None}}


_DECIDE_EXAMPLES = {
    "1. SESSION_START": {"value": {
        "session_id": "S-DOCS-1", "seq": 1, "received_at": "2026-12-10T22:00:00+06:00",
        "ts": "2026-12-10T22:00:00+06:00", "type": "SESSION_START",
        "config": {"night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
                   "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
                   "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 200000}],
                   "rules": {"version": "DOCS-1", "default": {"decision": "APPROVE", "reason": "NONE"},
                             "rules": [{"id": "R-BIG", "priority": 10, "enabled": True,
                                        "text": "If the transfer amount is 50000 Taka or more, hold it as "
                                                "a social engineering scam and keep checking the rest."}]}}}},
    "2. TRANSFER under 50000": {"value": _transfer(2, 49999, 1)},
    "3. TRANSFER at 50000": {"value": _transfer(3, 50000, 2)},
}


def _json(status: int, body: dict) -> Response:
    return Response(content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


@app.get("/health")
async def health() -> Response:
    return _json(200, {"status": "ok"})


@app.post("/decide", openapi_extra={"requestBody": {"required": True, "content": {
    "application/json": {"schema": {"type": "object"}, "examples": _DECIDE_EXAMPLES}}}})
async def decide(request: Request) -> Response:
    raw = await request.body()
    status, body = await engine.handle(raw)
    return _json(status, body)


@app.get("/stats")
async def stats() -> Response:
    return _json(200, {**engine.stats, "live_sessions": len(engine.sessions),
                       "models": engine.compiler.models, "compiler": engine.compiler.stats})


@app.exception_handler(Exception)
async def _unhandled(_req: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
    logging.getLogger("nightwatch").exception("unhandled error: %s", exc)
    return JSONResponse({"error": "INTERNAL"}, status_code=500)
