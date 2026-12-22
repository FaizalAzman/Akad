"""The result of a validation run and its stable JSON form.

:meth:`ValidationResult.to_dict` gives the documented result format
(``schema_version`` :data:`RESULT_SCHEMA_VERSION`); its JSON Schema is
``schemas/result-v1.json``, also shipped in the package (see
:mod:`akad.result_schema`). :meth:`ValidationResult.from_dict` reads it back.
"""
from __future__ import annotations

import datetime as dt
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from akad.models.contract import DataContract

RESULT_SCHEMA_VERSION = "1.2"
"""Version of the :meth:`ValidationResult.to_dict` format. A new minor version
(1.1, 1.2 ...) only adds fields; a change that removes or retypes a field
would be 2.0.

1.1 (Akad 3.4.0) added the clause status ``WARN`` and its count in
``clause_counts``, and the ``distribution.*`` clause types. 1.2 (Akad 3.5.0)
added the clause types ``periods.missing`` and ``schema.file_schema``."""


class ClauseStatus(StrEnum):
    """The outcome of one clause.

    ``WARN`` is a failure of a check the contract sets to ``on_fail: warn``:
    it is reported like ``FAIL`` but does not make the run a breach.
    """

    PASS    = "PASS"  # noqa: S105 — enum member, not a credential
    FAIL    = "FAIL"
    SKIPPED = "SKIPPED"
    ERROR   = "ERROR"
    WARN    = "WARN"


FAILED_STATUSES = frozenset({ClauseStatus.FAIL, ClauseStatus.WARN})
"""Statuses of a check that found a violation, whether or not it breaches."""


def apply_on_fail(results: list[ClauseResult], on_fail: str | None) -> list[ClauseResult]:
    """*results* with every ``FAIL`` turned into ``WARN`` when *on_fail* is
    ``"warn"`` (the contract's ``on_fail`` of the check that produced them).
    ``ERROR``, ``SKIPPED`` and ``PASS`` are left alone: a check that could
    not run is not a warning. Changes the clauses in place and returns the list."""
    if on_fail == "warn":
        for clause in results:
            if clause.status == ClauseStatus.FAIL:
                clause.status = ClauseStatus.WARN
    return results


class OverallStatus(StrEnum):
    COMPLIANT = "COMPLIANT"
    BREACH    = "BREACH"
    ERROR     = "ERROR"


def json_safe(value: Any) -> Any:  # noqa: C901 — one branch per type family
    """*value* as plain JSON data: ``None``, bool, int, float, str, list or dict.

    - integers and finite floats stay numbers (NumPy scalars become Python
      numbers); NaN and infinities become the strings ``"NaN"``,
      ``"Infinity"`` and ``"-Infinity"``, which JSON cannot hold as numbers;
    - :class:`~decimal.Decimal` becomes a **string** (``"12.50"``), so no digit
      is lost;
    - dates, datetimes and times become ISO 8601 strings, timedeltas ISO 8601
      durations; ``pd.NaT`` and ``pd.NA`` become ``None``;
    - enums become their value; tuples, sets and arrays become lists (sets
      sorted); mapping keys become strings;
    - anything else becomes ``str(value)``.

    JSON data passes through unchanged, so applying it twice changes nothing.
    """
    if value is None or isinstance(value, bool | str):
        return value
    if value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return float(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, np.datetime64):
        value = pd.Timestamp(value)
    elif isinstance(value, np.timedelta64):
        value = pd.Timedelta(value)
    elif isinstance(value, np.generic):
        return json_safe(value.item())
    if value is pd.NaT:
        return None
    if isinstance(value, dt.date | dt.time):   # datetime and pd.Timestamp are dates
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return pd.Timedelta(value).isoformat()
    if isinstance(value, Enum):
        return json_safe(value.value)
    if isinstance(value, Mapping):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, set | frozenset):
        return sorted((json_safe(v) for v in value), key=repr)
    if isinstance(value, list | tuple | np.ndarray | pd.Series | pd.Index):
        return [json_safe(v) for v in value]
    return str(value)


def _iso_utc(moment: dt.datetime) -> str:
    """ISO 8601 in UTC; a naive datetime is taken to be UTC already."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return moment.astimezone(dt.UTC).isoformat()


@dataclass
class ClauseResult:
    """The outcome of one contract clause or rule.

    *expected* and *observed* may hold any value; :meth:`to_dict` converts
    them with :func:`json_safe`. Built-in clauses put a dict in each, with the
    keys :data:`akad.result_schema.BUILTIN_CLAUSE_TYPES` lists for the clause
    type (``{"error": ...}`` / ``{"reason": ...}`` as *observed* of an ERROR /
    SKIPPED clause). *message* is the human-readable explanation (empty for a
    pass).
    """

    clause_type:   str
    clause_target: str | None
    status:        ClauseStatus
    expected:      Any
    observed:      Any
    message:       str
    # Set for rules that carry them (see akad.rules.runner). They stay out of
    # to_dict() when unset, so results of 2.0.0 contracts are unchanged.
    rule_id:        str | None = None
    source:         list[dict[str, Any]] | None = None   # the rule's source clause(s)
    violating_keys: list[dict[str, Any]] | None = None   # sorted, at most max_keys

    def to_dict(self) -> dict[str, Any]:
        """The clause as JSON data (see :func:`json_safe` for ``expected``,
        ``observed`` and the keys). ``rule_id``, ``source`` and
        ``violating_keys`` are left out when unset."""
        data: dict[str, Any] = {
            "clause_type":   self.clause_type,
            "clause_target": self.clause_target,
            "status":        ClauseStatus(self.status).value,
            "expected":      json_safe(self.expected),
            "observed":      json_safe(self.observed),
            "message":       self.message,
        }
        for name in ("rule_id", "source", "violating_keys"):
            value = getattr(self, name)
            if value is not None:
                data[name] = json_safe(value)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClauseResult:
        """Rebuild a clause from :meth:`to_dict` output."""
        return cls(
            clause_type=data["clause_type"],
            clause_target=data.get("clause_target"),
            status=ClauseStatus(data["status"]),
            expected=data.get("expected"),
            observed=data.get("observed"),
            message=data.get("message", ""),
            rule_id=data.get("rule_id"),
            source=data.get("source"),
            violating_keys=data.get("violating_keys"),
        )

    @classmethod
    def check(
        cls,
        clause_type: str,
        clause_target: str | None,
        ok: bool,
        *,
        expected: Any,
        observed: Any,
        fail_message: str = "",
    ) -> ClauseResult:
        """Build a PASS/FAIL clause — the shape every validator repeats."""
        return cls(
            clause_type=clause_type,
            clause_target=clause_target,
            status=ClauseStatus.PASS if ok else ClauseStatus.FAIL,
            expected=expected,
            observed=observed,
            message="" if ok else fail_message,
        )


@dataclass
class ValidationResult:
    """The outcome of one validation run: overall status and every clause.

    :meth:`to_dict` gives the stable JSON form (see the "Result format" docs
    page) and :meth:`from_dict` reads it back. The engine sets ``run_id``,
    ``validated_at`` (start of the run) and ``duration_ms``.
    """

    contract_name:    str
    contract_version: str
    dataset_location: str
    validated_at:     dt.datetime
    overall_status:   OverallStatus
    clause_results:   list[ClauseResult] = field(default_factory=list)
    row_count:        int | None = None
    error_message:    str | None = None
    run_id:           str | None = None     # set by the engine when the run starts
    duration_ms:      float | None = None   # engine start to result

    @property
    def is_breach(self) -> bool:
        return self.overall_status == OverallStatus.BREACH

    @property
    def failed_clauses(self) -> list[ClauseResult]:
        return [c for c in self.clause_results if c.status == ClauseStatus.FAIL]

    @property
    def errored_clauses(self) -> list[ClauseResult]:
        return [c for c in self.clause_results if c.status == ClauseStatus.ERROR]

    @property
    def warned_clauses(self) -> list[ClauseResult]:
        """Clauses that failed a check set to ``on_fail: warn``: reported, not a breach."""
        return [c for c in self.clause_results if c.status == ClauseStatus.WARN]

    @property
    def clause_counts(self) -> dict[str, int]:
        """Clauses per status: ``{"PASS": 12, "FAIL": 1, "SKIPPED": 0, "ERROR": 0, "WARN": 2}``."""
        counts = dict.fromkeys((s.value for s in ClauseStatus), 0)
        for c in self.clause_results:
            counts[ClauseStatus(c.status).value] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        """The result as JSON data, in the documented result format.

        ``schema_version`` is :data:`RESULT_SCHEMA_VERSION`; the JSON Schema
        is ``schemas/result-v1.json`` (:func:`akad.result_schema.load_result_schema`).
        Every clause is included, whatever its status. ``validated_at`` is
        ISO 8601 in UTC. ``clause_counts`` is derived from the clauses.
        """
        return {
            "schema_version":   RESULT_SCHEMA_VERSION,
            "run_id":           self.run_id,
            "contract_name":    self.contract_name,
            "contract_version": self.contract_version,
            "dataset_location": self.dataset_location,
            "validated_at":     _iso_utc(self.validated_at),
            "duration_ms":      self.duration_ms,
            "overall_status":   OverallStatus(self.overall_status).value,
            "row_count":        self.row_count,
            "error_message":    self.error_message,
            "clause_counts":    self.clause_counts,
            "clause_results":   [c.to_dict() for c in self.clause_results],
        }

    def to_html(self, contract: DataContract | None = None) -> str:
        """The run as one self-contained HTML evidence page (inline CSS, no
        script, no external resource); see :func:`akad.report.to_html`.

        *contract* (the :class:`~akad.models.contract.DataContract` that was
        run) adds its metadata and every rule with its severity, override
        column, effective dates and sources. The page shows this result as
        it is: pass :func:`akad.redact_result` output to keep data values out.
        """
        from akad.report import to_html

        return to_html(self, contract)

    def to_markdown(self, contract: DataContract | None = None) -> str:
        """The run as one Markdown evidence page; see :meth:`to_html` and
        :func:`akad.report.to_markdown`."""
        from akad.report import to_markdown

        return to_markdown(self, contract)

    def to_junit_xml(self) -> str:
        """The run as JUnit XML: one test suite, one test case per clause
        (``FAIL`` a failure, ``ERROR`` an error, ``SKIPPED`` skipped); see
        :func:`akad.report.to_junit_xml`."""
        from akad.report import to_junit_xml

        return to_junit_xml(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ValidationResult:
        """Rebuild a result from :meth:`to_dict` output.

        ``to_dict() -> from_dict() -> to_dict()`` gives the same dict.
        Payloads without ``schema_version`` (written by earlier releases)
        are read too; a ``schema_version`` other than 1.x raises :class:`ValueError`.
        ``clause_counts`` is ignored: it is recomputed from the clauses.
        """
        version = data.get("schema_version")
        if version is not None and str(version).split(".")[0] != RESULT_SCHEMA_VERSION.split(".")[0]:
            raise ValueError(
                f"Unsupported result schema_version {version!r}: this Akad reads "
                f"{RESULT_SCHEMA_VERSION.split('.')[0]}.x"
            )
        return cls(
            contract_name=data["contract_name"],
            contract_version=data["contract_version"],
            dataset_location=data.get("dataset_location", ""),
            validated_at=dt.datetime.fromisoformat(data["validated_at"]),
            overall_status=OverallStatus(data["overall_status"]),
            clause_results=[ClauseResult.from_dict(c) for c in data.get("clause_results", [])],
            row_count=data.get("row_count"),
            error_message=data.get("error_message"),
            run_id=data.get("run_id"),
            duration_ms=data.get("duration_ms"),
        )
