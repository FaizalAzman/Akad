"""Akad Observability Dashboard.

A small FastAPI + Jinja2 app that renders the contract registry's data:
overview stats, per-contract validation history, breach history, and
contract discovery/search. Server-rendered HTML styled with Tailwind
(loaded from the CDN — no frontend build step).
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from akad.registry_client import auth_headers

log = logging.getLogger(__name__)
REGISTRY_URL = os.environ.get("REGISTRY_URL", "http://localhost:8000")

app = FastAPI(title="Akad Dashboard")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@app.middleware("http")
async def _dashboard_auth(request: Request, call_next):
    expected_basic = os.environ.get("AKAD_DASHBOARD_AUTH", "").strip()
    expected_bearer = os.environ.get("AKAD_DASHBOARD_TOKEN", "").strip()
    if expected_basic or expected_bearer:
        auth = request.headers.get("authorization", "")
        authorized = False
        if expected_bearer and auth.lower().startswith("bearer "):
            presented = auth.split(" ", 1)[1].strip()
            authorized = hmac.compare_digest(presented.encode(), expected_bearer.encode())
        elif expected_basic and auth.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth.split(" ", 1)[1].strip()).decode("utf-8")
                authorized = hmac.compare_digest(decoded.encode(), expected_basic.encode())
            except Exception:
                authorized = False
        if not authorized:
            return Response(
                status_code=401,
                content="Authentication required",
                headers={"WWW-Authenticate": 'Basic realm="Akad Dashboard"'},
            )
    return await call_next(request)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'none'",
    )
    return response


async def _get(path: str) -> list | dict:
    # $AKAD_API_TOKEN is only needed when the registry requires auth for reads.
    async with httpx.AsyncClient(base_url=REGISTRY_URL, headers=auth_headers(None), timeout=5) as client:
        resp = await client.get(path)
        resp.raise_for_status()
        return resp.json()


@app.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    error: str | None = None
    contracts: list = []
    results: list = []

    try:
        contracts = await _get("/contracts/")
        results = await _get("/validation-results/?limit=100")
    except Exception:
        log.exception("Dashboard overview failed to query registry")
        error = "Unable to reach the Akad registry."

    counts = {"COMPLIANT": 0, "BREACH": 0, "ERROR": 0}
    for r in results:
        counts[r["overall_status"]] = counts.get(r["overall_status"], 0) + 1

    breach_events = [r for r in results if r["overall_status"] == "BREACH"][:10]

    return templates.TemplateResponse(request, "index.html", {
        "active": "overview",
        "error": error,
        "contracts": contracts,
        "counts": counts,
        "breach_events": breach_events,
    })


@app.get("/contracts/{name}", response_class=HTMLResponse)
async def contract_detail(request: Request, name: str):
    error: str | None = None
    detail: dict | None = None
    detail_json: str | None = None
    results: list = []
    encoded = quote(name, safe="")

    try:
        detail = await _get(f"/contracts/{encoded}")
        detail_json = json.dumps(detail["content"], indent=2)
        results = await _get(f"/validation-results/?contract_name={encoded}&limit=30")
    except Exception:
        log.exception("Dashboard contract_detail failed for %r", name)
        error = "Unable to load contract details from the Akad registry."

    return templates.TemplateResponse(request, "contract_detail.html", {
        "active": "overview",
        "error": error,
        "name": name,
        "detail": detail,
        "detail_json": detail_json,
        "results": results,
    })


@app.get("/breaches", response_class=HTMLResponse)
async def breaches(
    request: Request,
    status: list[str] = Query(default=["BREACH", "ERROR"]),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    error: str | None = None
    results: list = []

    try:
        results = await _get(f"/validation-results/?limit={limit}&offset={offset}")
    except Exception:
        log.exception("Dashboard breaches failed to query registry")
        error = "Unable to load breach history from the Akad registry."

    filtered = [r for r in results if r["overall_status"] in status] if status else results

    return templates.TemplateResponse(request, "breaches.html", {
        "active": "breaches",
        "error": error,
        "results": filtered,
        "selected_status": status,
        "all_statuses": ["COMPLIANT", "BREACH", "ERROR"],
    })


@app.get("/discovery", response_class=HTMLResponse)
async def discovery(request: Request, q: str = ""):
    error: str | None = None
    contracts: list = []

    try:
        contracts = await _get("/contracts/")
    except Exception:
        log.exception("Dashboard discovery failed to query registry")
        error = "Unable to load contracts from the Akad registry."

    if q:
        contracts = [c for c in contracts if q.lower() in c["name"].lower()]

    return templates.TemplateResponse(request, "discovery.html", {
        "active": "discovery",
        "error": error,
        "contracts": contracts,
        "query": q,
    })
