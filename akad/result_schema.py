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

REDACTED = "[REDACTED]"   # akad.secrets.REDACTED (not imported: akad.secrets imports this module)

_RULE_SECTIONS = ("row_rule", "aggregate_rule", "reconciliation_rule", "temporal_rule", "transition_rule")
_VALIDATOR_CLASSES = (
    "SchemaValidator", "FreshnessValidator", "VolumeValidator", "QualityValidator", "DistributionValidator",
    "BusinessRuleValidator",
    "RowValidator", "AggregateValidator", "ReconciliationValidator", "TemporalValidator", "TransitionValidator",
)
_PERCENT_OBSERVED = ("percentage", "count", "total")
_ROWS_OBSERVED = ("count", "total", "unexpected")   # the row-level quality checks (3.4.0)
LIMIT_EXPECTED = ("max_violations", "max_violation_percentage")
"""``expected`` keys of a check that sets a violation limit (one of them)."""
LIMIT_OBSERVED = ("violating_rows", "total_rows", "percentage")
"""``observed`` keys a check with a violation limit adds when it passes, fails or warns."""
LIMIT_CLAUSE_TYPES = (
    "schema.allowed_values", "quality.min_value", "quality.max_value", "quality.pattern", "quality.min_length",
    "quality.max_length", "quality.precision", "business_rule", "row_rule",
)
"""The clause types whose check can set a violation limit."""
_JUDGED = ["PASS", "FAIL", "WARN"]   # statuses whose observed is the check's own object
_CLAUSE_COUNTS_SINCE_1_0 = ("PASS", "FAIL", "SKIPPED", "ERROR")
_DISTRIBUTION_OBSERVED = ("metric", "value", "non_null", "total")
_DISTRIBUTION_BOUNDED = tuple(
    f"distribution.{m}" for m in ("mean", "stddev", "distinct_count", "distinct_ratio", "sum")
)
_TREND_OBSERVED = ("percentage", "previous_period", "previous_rows", "current_period", "current_rows")

BUILTIN_CLAUSE_TYPES: dict[str, tuple[tuple[str, ...], tuple[str, ...] | None]] = {
    "schema.duplicate_columns":     (("count",), ("count",)),
    "schema.column_exists":         (("present",), ("present",)),
    "schema.column_type":           (("type",), ("dtype",)),
    "schema.column_nullable":       (("nulls",), ("nulls",)),
    "schema.declared_nullable":     (("nullable",), ("nullable",)),   # akad compat
    "schema.allowed_values":        (("allowed",), ("unexpected", "count")),
    "schema.no_extra_columns":      (("extra_columns",), ("extra_columns",)),
    "schema.file_schema":           (
        ("files_differing",), ("files_differing", "files_checked", "problem", "files"),
    ),
    "quality":                      (("present",), ("present",)),
    "quality.null_percentage":      (("max_percentage",), _PERCENT_OBSERVED),
    "quality.duplicate_percentage": (("max_percentage",), _PERCENT_OBSERVED),
    "quality.min_value":            (("min",), ("min",)),
    "quality.max_value":            (("max",), ("max",)),
    "quality.pattern":              (("pattern",), _ROWS_OBSERVED),
    "quality.min_length":           (("min_length",), _ROWS_OBSERVED),
    "quality.max_length":           (("max_length",), _ROWS_OBSERVED),
    "quality.unique":               (("unique",), _ROWS_OBSERVED),
    "quality.precision":            (("precision", "scale"), _ROWS_OBSERVED),
    "distribution":                 (("present",), ("present",)),
    **dict.fromkeys(_DISTRIBUTION_BOUNDED, ((), _DISTRIBUTION_OBSERVED)),
    "distribution.quantile":        (("quantile",), _DISTRIBUTION_OBSERVED),
    "distribution.psi":             (("max_psi",), (*_DISTRIBUTION_OBSERVED, "proportions", "outside")),
    "volume.min_rows":              (("min_rows",), ("rows",)),
    "volume.max_rows":              (("max_rows",), ("rows",)),
    "volume.max_drop_percentage":   (("max_percentage",), _TREND_OBSERVED),
    "volume.max_spike_percentage":  (("max_percentage",), _TREND_OBSERVED),
    "freshness":                    (("max_age_hours", "via"), ("age_hours", "latest")),
    "business_rule":                (("violating_rows", "assertion"), ("violating_rows",)),
    "business_rule.error":          (("violating_rows", "assertion"), None),
    **dict.fromkeys(_RULE_SECTIONS, (("violating_keys", "assertion"), ("violating_keys",))),
    **{f"{t}.error": (("violating_keys",), None) for t in _RULE_SECTIONS},
    "periods":                      ((), None),
    "periods.missing":              (
        ("missing_periods",), ("missing_periods", "requested_periods", "periods"),
    ),
    "RuleContext":                  ((), None),
    **dict.fromkeys(_VALIDATOR_CLASSES, ((), None)),
}
"""Every clause type the built-in validators and the engine report: the keys
its ``expected`` object always has, and the keys its ``observed`` object has
when the clause passes, fails or warns (``None``: the type is only ever
ERROR). Whatever the type, ``observed`` is ``{"error": ...}`` for ERROR and
``{"reason": ...}`` for SKIPPED. A check with a violation limit adds
:data:`LIMIT_EXPECTED` and :data:`LIMIT_OBSERVED` keys (result format 1.1).
The "Result format" docs page describes each one."""


def _builtin_clause_rules() -> list[dict[str, Any]]:
    """``allOf`` of the clause object: the shape of every built-in clause type."""
    redacted = {"$ref": "#/$defs/redacted"}
    rules: list[dict[str, Any]] = [{
        # Every built-in type: observed of ERROR and SKIPPED.
        "if": {"properties": {"clause_type": {"enum": list(BUILTIN_CLAUSE_TYPES)}}, "required": ["clause_type"]},
        "then": {"allOf": [
            _when_status(["ERROR"], {"anyOf": [redacted, {"$ref": "#/$defs/error_observed"}]}),
            _when_status(["SKIPPED"], {"$ref": "#/$defs/skipped_observed"}),
        ]},
    }]
    for clause_type, (expected, observed) in BUILTIN_CLAUSE_TYPES.items():
        then: dict[str, Any] = {"properties": {"expected": {"type": "object", "required": list(expected)}}}
        if observed is None:
            then["properties"]["status"] = {"const": "ERROR"}
        else:
            then["allOf"] = [_when_status(
                _JUDGED, {"anyOf": [redacted, {"type": "object", "required": list(observed)}]},
            )]
        rules.append({
            "if": {"properties": {"clause_type": {"const": clause_type}}, "required": ["clause_type"]},
            "then": then,
        })
    # A check with a violation limit reports the rows it counted.
    rules.append({
        "if": {
            "properties": {
                "clause_type": {"enum": list(LIMIT_CLAUSE_TYPES)},
                "expected": {"anyOf": [{"required": [key]} for key in LIMIT_EXPECTED]},
            },
            "required": ["clause_type", "expected"],
        },
        "then": {"allOf": [_when_status(
            _JUDGED, {"anyOf": [redacted, {"type": "object", "required": list(LIMIT_OBSERVED)}]},
        )]},
    })
    return rules


def _when_status(statuses: list[str], observed: dict[str, Any]) -> dict[str, Any]:
    return {
        "if": {"properties": {"status": {"enum": statuses}}, "required": ["status"]},
        "then": {"properties": {"observed": observed}},
    }


def result_json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) of :meth:`ValidationResult.to_dict`, version 1.x.

    Objects allow further keys: a minor version (1.1, 1.2 ...) may add
    fields, and consumers should ignore keys they do not know. Each clause
    type of :data:`BUILTIN_CLAUSE_TYPES` is held to its shape; other clause
    types (custom validators) may carry any JSON value.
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
                "description": "Number of clauses per status. WARN was added in 1.1.",
                "type": "object",
                "required": list(_CLAUSE_COUNTS_SINCE_1_0),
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
                    "status": {
                        "description": (
                            "PASS, FAIL, SKIPPED or ERROR; WARN (since 1.1) is a failed check that the "
                            "contract sets to on_fail: warn, which does not make the run a breach."
                        ),
                        "enum": statuses,
                    },
                    "expected": {
                        "description": (
                            "What the contract asks for: an object for built-in clauses (see allOf). "
                            + _VALUE_NOTE
                        ),
                        "type": _VALUE_TYPES,
                    },
                    "observed": {
                        "description": (
                            "What the data showed: an object for built-in clauses (see allOf), "
                            f'or "{REDACTED}" for a failed, warned or errored clause of a redacted result. '
                            + _VALUE_NOTE
                        ),
                        "type": _VALUE_TYPES,
                    },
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
                "allOf": _builtin_clause_rules(),
            },
            "redacted": {"description": "observed of a failed, warned or errored clause in a redacted result.",
                         "const": REDACTED},
            "error_observed": {
                "description": "observed of an ERROR clause: why it could not be evaluated.",
                "type": "object",
                "required": ["error"],
                "properties": {"error": {"type": "string"}},
            },
            "skipped_observed": {
                "description": "observed of a SKIPPED clause: why it was not checked.",
                "type": "object",
                "required": ["reason"],
                "properties": {"reason": {"type": "string"}},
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
