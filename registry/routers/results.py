from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from registry.auth import AuthIdentity, require_admin_token, require_report_token
from registry.database import get_db
from registry.models import ValidationResultRecord
from registry.schemas import ValidationResultDetail, ValidationResultRequest, ValidationResultSummary

router = APIRouter()

_OPTIONAL_CLAUSE_FIELDS = ("rule_id", "source", "violating_keys")


def _clause_dict(clause) -> dict:
    """A clause result as stored: the optional fields are left out when unset,
    so results from clients that never send them are stored as before."""
    data = clause.model_dump()
    for name in _OPTIONAL_CLAUSE_FIELDS:
        if data.get(name) is None:
            data.pop(name, None)
    return data


@router.post("/", status_code=201, response_model=ValidationResultSummary,
             dependencies=[Depends(require_report_token)])
def store_result(req: ValidationResultRequest, response: Response, db: Session = Depends(get_db)):
    # Idempotency on retries: if an identical run was already persisted, return it (200).
    existing = (
        db.query(ValidationResultRecord)
        .filter(
            ValidationResultRecord.contract_name == req.contract_name,
            ValidationResultRecord.contract_version == req.contract_version,
            ValidationResultRecord.dataset_location == req.dataset_location,
            ValidationResultRecord.validated_at == req.validated_at,
            ValidationResultRecord.overall_status == req.overall_status,
        )
        .first()
    )
    if existing:
        response.status_code = 200
        return existing

    record = ValidationResultRecord(
        contract_name=req.contract_name,
        contract_version=req.contract_version,
        dataset_location=req.dataset_location,
        validated_at=req.validated_at,
        overall_status=req.overall_status,
        row_count=req.row_count,
        clause_results=json.dumps([_clause_dict(c) for c in req.clause_results]),
        error_message=req.error_message,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@router.get("/", response_model=list[ValidationResultSummary])
def list_results(
    contract_name: str | None = Query(None),
    limit:         int           = Query(50, ge=1, le=500),
    offset:        int           = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    q = db.query(ValidationResultRecord)
    if contract_name:
        q = q.filter(ValidationResultRecord.contract_name == contract_name)
    return q.order_by(ValidationResultRecord.validated_at.desc()).offset(offset).limit(limit).all()


@router.delete("/purge")
def purge_results(
    older_than_days: int = Query(90, ge=1),
    actor: AuthIdentity = Depends(require_admin_token),
    db: Session = Depends(get_db),
):
    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    deleted = (
        db.query(ValidationResultRecord)
        .filter(ValidationResultRecord.validated_at < cutoff)
        .delete(synchronize_session=False)
    )
    db.commit()
    return {"deleted": deleted, "older_than_days": older_than_days, "actor": actor.token_id}


@router.get("/{result_id}", response_model=ValidationResultDetail)
def get_result(result_id: int, db: Session = Depends(get_db)):
    record = db.get(ValidationResultRecord, result_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"Validation result {result_id} not found")
    return record
