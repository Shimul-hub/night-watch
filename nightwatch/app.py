"""HTTP layer.  Run with a SINGLE worker process: nights live in memory.

    uvicorn nightwatch.app:app --host 0.0.0.0 --port $PORT --workers 1
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager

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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global engine
    engine = NightWatch()
    await engine.recover()  # no-op unless NW_JOURNAL_PATH is set
    try:
        yield
    finally:
        engine.journal.close()
        await engine.compiler.aclose()


app = FastAPI(title="Night Watch", version="1.0.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


def _json(status: int, body: dict) -> Response:
    return Response(content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


@app.get("/health")
async def health() -> Response:
    return _json(200, {"status": "ok"})


@app.post("/decide")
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
