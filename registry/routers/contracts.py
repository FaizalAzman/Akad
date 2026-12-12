from __future__ import annotations

import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from registry.auth import AuthIdentity, require_publish_token
from registry.database import get_db
from registry.models import ContractRecord
from registry.schemas import (
    ContractDetail,
    ContractPublishRequest,
    ContractSummary,
    canonical_content_hash,
)

log = logging.getLogger(__name__)
router = APIRouter()

_SEMVER_CORE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(.*)$")


def _semver_key(version: str) -> tuple[int, int, int, int, str]:
    m = _SEMVER_CORE.match(version)
    if not m:
        return (0, 0, 0, 0, version)
    major, minor, patch, rest = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    # Release version (no pre-release suffix) sorts above pre-release (-alpha)
    is_release = 0 if rest.startswith("-") else 1
    return (major, minor, patch, is_release, rest)


def _get_or_404(db: Session, *filters: Any, detail: str) -> ContractRecord:
    record = db.query(ContractRecord).filter(*filters).first()
    if not record:
        raise HTTPException(status_code=404, detail=detail)
    return record


@router.post("/", status_code=201, response_model=ContractSummary,
             responses={200: {"description": "Identical version already published (no-op)"},
                        409: {"description": "Version already published with different content"}})
def publish_contract(
    req: ContractPublishRequest,
    response: Response,
    promote: bool = Query(False, description="Force this version to become current even if older"),
    actor: AuthIdentity = Depends(require_publish_token),
    db: Session = Depends(get_db),
):
    """Publish a new contract version and update ``current`` when it is >= the
    current SemVer (or when ``promote=true``).

    Published versions are immutable. Re-publishing a version with identical
    content is a no-op (200), so CI can safely re-run; different content under
    an existing version is rejected (409) and needs a new version number.
    """
    metadata = req.content.get("metadata") or {}
    if metadata.get("name", req.name) != req.name or metadata.get("version", req.version) != req.version:
        raise HTTPException(
            status_code=422,
            detail="name and version must match the contract's metadata.name and metadata.version",
        )

    existing = db.query(ContractRecord).filter(
        ContractRecord.name == req.name, ContractRecord.version == req.version,
    ).first()
    if existing:
        if json.loads(existing.content) == req.content:
            response.status_code = 200
            return existing
        raise HTTPException(
            status_code=409,
            detail=f'Contract "{req.name}" v{req.version} is already published with different '
                   f"content. Published versions are immutable: publish a new version instead.",
        )

    current = db.query(ContractRecord).filter(
        ContractRecord.name == req.name,
        ContractRecord.is_current.is_(True),
    ).first()
    make_current = (
        current is None
        or promote
        or _semver_key(req.version) >= _semver_key(current.version)
    )
    if make_current and current is not None:
        current.is_current = False

    record = ContractRecord(
        name=req.name,
        version=req.version,
        content=json.dumps(req.content),
        is_current=make_current,
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # If a concurrent publish of the exact same version+content won the race, treat as idempotent 200.
        raced = db.query(ContractRecord).filter(
            ContractRecord.name == req.name, ContractRecord.version == req.version,
        ).first()
        if raced and json.loads(raced.content) == req.content:
            response.status_code = 200
            return raced
        raise HTTPException(
            status_code=409,
            detail=f'Contract "{req.name}" was published concurrently by another request; retry.',
        ) from exc
    db.refresh(record)
    digest = canonical_content_hash(req.content)
    response.headers["X-Contract-SHA256"] = digest
    log.info(
        "AUDIT actor=%s role=%s action=publish_contract contract=%s version=%s sha256=%s",
        actor.token_id,
        actor.role,
        req.name,
        req.version,
        digest,
    )
    return record


@router.get("/", response_model=list[ContractSummary])
def list_contracts(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    return (
        db.query(ContractRecord)
        .filter(ContractRecord.is_current.is_(True))
        .order_by(ContractRecord.name.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )


@router.get("/{name}", response_model=ContractDetail)
def get_contract(name: str, response: Response, db: Session = Depends(get_db)):
    record = _get_or_404(
        db, ContractRecord.name == name, ContractRecord.is_current.is_(True),
        detail=f'Contract "{name}" not found',
    )
    response.headers["X-Contract-SHA256"] = canonical_content_hash(json.loads(record.content))
    return record


@router.get("/{name}/versions", response_model=list[ContractSummary])
def list_versions(
    name: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    return (
        db.query(ContractRecord)
        .filter(ContractRecord.name == name)
        .order_by(ContractRecord.published_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


@router.get("/{name}/versions/{version}", response_model=ContractDetail)
def get_version(name: str, version: str, db: Session = Depends(get_db)):
    return _get_or_404(
        db, ContractRecord.name == name, ContractRecord.version == version,
        detail=f'Contract "{name}" v{version} not found',
    )
