from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from registry.auth import require_read_access
from registry.database import run_migrations
from registry.routers import contracts, health, results

DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.environ.get("AKAD_AUTO_MIGRATE", "1").lower() not in ("0", "false", "no"):
        run_migrations()
    yield


app = FastAPI(
    title="Akad Contract Registry",
    description="Contract storage, versioning, and breach history for the Akad data contract framework",
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def _limit_payload_size(request: Request, call_next):
    max_bytes = int(os.environ.get("AKAD_MAX_BODY_BYTES", str(DEFAULT_MAX_BODY_BYTES)))
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > max_bytes:
        return JSONResponse(status_code=413, content={"detail": "Request payload too large"})
    return await call_next(request)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Content-Security-Policy", "default-src 'none'")
    return response

_read_access = [Depends(require_read_access)]  # no-op unless reads require auth

app.include_router(contracts.router, prefix="/contracts",          tags=["Contracts"],          dependencies=_read_access)
app.include_router(results.router,   prefix="/validation-results", tags=["Validation Results"], dependencies=_read_access)
app.include_router(health.router,    prefix="/health",             tags=["Health"])


@app.get("/metrics", tags=["Health"], dependencies=_read_access)
def get_metrics():
    from akad import metrics

    return {"counters": metrics.snapshot()}
