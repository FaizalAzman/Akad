from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from registry.database import engine

log = logging.getLogger(__name__)
router = APIRouter()


@router.get("/")
def health():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "db": "connected"}
    except Exception:
        log.exception("Registry database health check failed")
        return JSONResponse(status_code=503, content={"status": "degraded", "db": "unavailable"})
