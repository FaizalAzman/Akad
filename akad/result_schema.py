"""JSON Schema of the validation result format (:meth:`ValidationResult.to_dict`).

:func:`result_json_schema` builds the schema; the committed copies,
``schemas/result-v1.json`` at the repository root and
``akad/schemas/result-v1.json`` in the package, are written from it::

    uv run python -m akad.result_schema

A test fails when a committed copy differs from :func:`result_json_schema`.
:func:`load_result_schema` reads the packaged copy with
:mod:`importlib.resources`, so an installed Akad can validate results::

    import jsonschema
    from akad.result_schema import load_result_schema

    jsonschema.validate(result.to_dict(), load_result_schema())
"""
from __future__ import annotations

import json
import sys
from importlib import resources
from pathlib import Path
from typing import Any

from akad.models.result import RESULT_SCHEMA_VERSION, ClauseStatus, OverallStatus

SCHEMA_FILE = "result-v1.json"
SCHEMA_ID = f"https://raw.githubusercontent.com/FaizalAzman/Akad/main/schemas/{SCHEMA_FILE}"

_VALUE_NOTE = (
    "Any JSON value. Numbers stay numbers; Decimal values are strings (every digit kept); "
    "dates and datetimes are ISO 8601 strings; NaN and infinities are the strings "
    '"NaN", "Infinity" and "-Infinity".'
)
_VALUE_TYPES = ["null", "boolean", "number", "string", "array", "object"]


def result_json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) of :meth:`ValidationResult.to_dict`, version 1.x.

    Objects allow further keys: a minor version (1.1, 1.2 ...) may add
    fields, and consumers should ignore keys they do not know.
    """
    major = RESULT_SCHEMA_VERSION.split(".")[0]
    statuses = [s.value for s in ClauseStatus]
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": "Akad validation result",
        "description": (
            f"The result of one Akad validation run (ValidationResult.to_dict(), "
            f"`akad validate -o json`), schema_version {major}.x."
        ),
        "type": "object",
        "required": [
            "schema_version", "run_id", "contract_name", "contract_version", "dataset_location",
            "validated_at", "duration_ms", "overall_status", "row_count", "error_message",
            "clause_counts", "clause_results",
        ],
        "properties": {
            "schema_version": {
                "description": "Version of this format. Minor versions only add fields.",
                "type": "string",
                "pattern": rf"^{major}\.[0-9]+$",
            },
            "run_id": {
                "description": "Id of the run (32 hex characters); also in the run's log records as akad_run_id.",
                "type": ["string", "null"],
            },
            "contract_name": {"type": "string"},
            "contract_version": {"type": "string"},
            "dataset_location": {
                "description": "Where the dataset was read from, as the contract gives it (credentials masked).",
                "type": "string",
            },
            "validated_at": {
                "description": "Start of the run, ISO 8601 in UTC.",
                "type": "string",
                "format": "date-time",
            },
            "duration_ms": {
                "description": "Milliseconds from the start of the run to the result.",
                "type": ["number", "null"],
                "minimum": 0,
            },
            "overall_status": {"enum": [s.value for s in OverallStatus]},
            "row_count": {
                "description": "Rows checked; null when the dataset could not be read.",
                "type": ["integer", "null"],
                "minimum": 0,
            },
            "error_message": {
                "description": "Why the run could not be evaluated (overall_status ERROR without clauses).",
                "type": ["string", "null"],
            },
            "clause_counts": {
                "description": "Number of clauses per status.",
                "type": "object",
                "required": statuses,
                "properties": {s: {"type": "integer", "minimum": 0} for s in statuses},
                "additionalProperties": False,
            },
            "clause_results": {
                "description": "Every clause checked, whatever its status, in a deterministic order.",
                "type": "array",
                "items": {"$ref": "#/$defs/clause"},
            },
        },
        "$defs": {
            "clause": {
                "type": "object",
                "required": ["clause_type", "clause_target", "status", "expected", "observed", "message"],
                "properties": {
                    "clause_type": {"description": "e.g. schema.allowed_values, business_rule", "type": "string"},
                    "clause_target": {"description": "Column or rule name.", "type": ["string", "null"]},
                    "status": {"enum": statuses},
                    "expected": {"description": "What the contract asks for. " + _VALUE_NOTE, "type": _VALUE_TYPES},
                    "observed": {"description": "What the data showed. " + _VALUE_NOTE, "type": _VALUE_TYPES},
                    "message": {"description": "Human-readable explanation; empty for a pass.", "type": "string"},
                    "rule_id": {"description": "Present for rules that carry one.", "type": "string"},
                    "source": {
                        "description": "The clause(s) the rule enforces. Present when set.",
                        "type": "array",
                        "items": {"type": "object"},
                    },
                    "violating_keys": {
                        "description": "Keys of violating rows, sorted, at most max_keys. Present when set.",
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
            },
        },
    }


def schema_text() -> str:
    """:func:`result_json_schema` as the committed files hold it."""
    return json.dumps(result_json_schema(), indent=2, ensure_ascii=False) + "\n"


def load_result_schema() -> dict[str, Any]:
    """The packaged ``akad/schemas/result-v1.json``."""
    text = resources.files("akad").joinpath("schemas", SCHEMA_FILE).read_text(encoding="utf-8")
    schema: dict[str, Any] = json.loads(text)
    return schema


def schema_paths(repo_root: Path | None = None) -> list[Path]:
    """Where the schema is committed: the package copy and ``schemas/`` at the repo root."""
    package_dir = Path(__file__).resolve().parent
    root = repo_root or package_dir.parent
    return [package_dir / "schemas" / SCHEMA_FILE, root / "schemas" / SCHEMA_FILE]


def main() -> None:
    """Write the schema files (``python -m akad.result_schema``)."""
    text = schema_text()
    for path in schema_paths():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        sys.stdout.write(f"wrote {path}\n")


if __name__ == "__main__":
    main()
