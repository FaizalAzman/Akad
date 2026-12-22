from __future__ import annotations

import datetime as dt
import os
import re
import sys
import warnings
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar, Literal

import pydantic
from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)

from akad.rules.business_expr import check_business_expression
from akad.rules.expr import ExpressionError, check_expression


class UnknownContractKeyWarning(UserWarning):
    """A contract has a key Akad doesn't recognise, usually a typo such as
    `freshnes:` or `max_null_percentag:`. The key is ignored, so whatever
    rule it was meant to declare is not enforced.

    Since 3.3.0, :func:`akad.load_contract` (and so
    ``DataContractValidator(contract_path=...)`` and the CLI) raises an error
    on unknown keys instead. This warning is emitted only when the error is
    turned off with ``strict=False``, and when a :class:`DataContract` is
    built directly from a Python dict (``DataContract.model_validate``).
    """


_LEGACY_REMOVED_KEYS = frozenset({"catalog_uri", "namespace", "slack_webhook", "notifications"})

# Validation context key. "ignore" skips the unknown-key warning:
# akad.contract_loader reports unknown keys itself, with their full path.
UNKNOWN_KEYS_CONTEXT = "akad_unknown_keys"

# Akad's and pydantic's package directories: frames there are not user code.
_INTERNAL_DIRS = tuple(
    os.path.normcase(str(package_dir)) + os.sep
    for package_dir in (Path(__file__).absolute().parents[1], Path(pydantic.__file__).absolute().parent)
)


def external_stacklevel() -> int:
    """The ``stacklevel`` for :func:`warnings.warn` that points at the first
    frame outside Akad and pydantic, i.e. at the user's code. Call it from
    the function that calls ``warnings.warn``."""
    frame = sys._getframe(1)
    level = 1
    while frame.f_back is not None and os.path.normcase(frame.f_code.co_filename).startswith(_INTERNAL_DIRS):
        frame = frame.f_back
        level += 1
    return level


class _ContractModel(BaseModel):
    """Base for every contract section: warns about keys it doesn't define."""

    @classmethod
    def _known_keys(cls) -> set[str]:
        """The keys this section accepts: field names and their YAML aliases."""
        return set(cls.model_fields) | {f.alias for f in cls.model_fields.values() if f.alias}

    @classmethod
    def _expected_keys(cls) -> list[str]:
        """The keys this section accepts, as a contract spells them."""
        return sorted(f.alias or name for name, f in cls.model_fields.items())

    @classmethod
    def _normalise_keys(cls, data: dict[Any, Any]) -> dict[Any, Any]:
        # YAML 1.1 reads a bare `on:` key as the boolean true. Rules use
        # `on` for join keys, so give the key its name back.
        if True in data and "on" in cls._known_keys() and "on" not in data:
            return {("on" if k is True else k): v for k, v in data.items()}
        return data

    @classmethod
    def _unknown_keys(cls, data: dict[Any, Any]) -> list[str]:
        """The keys of *data* this section does not define. Legacy removed
        fields stored as null in old registry entries are not counted; any
        other unknown key is, even when its value is null."""
        known = cls._known_keys()
        return sorted(
            str(k) for k, v in data.items()
            if k not in known and not (v is None and str(k) in _LEGACY_REMOVED_KEYS)
        )

    @model_validator(mode="before")
    @classmethod
    def _warn_on_unknown_keys(cls, data: Any, info: ValidationInfo) -> Any:
        if isinstance(data, dict):
            data = cls._normalise_keys(data)
            context = info.context if isinstance(info.context, dict) else {}
            unknown = cls._unknown_keys(data)
            if unknown and context.get(UNKNOWN_KEYS_CONTEXT) != "ignore":
                warnings.warn(
                    f"{cls.__name__}: unknown key(s) {unknown} are ignored, so any rule they "
                    f"declare is not enforced. Expected one of: {cls._expected_keys()}",
                    UnknownContractKeyWarning,
                    stacklevel=external_stacklevel(),
                )
        return data


class ColumnType(StrEnum):
    STRING    = "string"
    INTEGER   = "integer"
    LONG      = "long"
    FLOAT     = "float"
    BOOLEAN   = "boolean"
    DATE      = "date"
    TIMESTAMP = "timestamp"
    DECIMAL   = "decimal"
    ARRAY     = "array"
    STRUCT    = "struct"


class _OmitUnsetExtras(_ContractModel):
    """Serialises without the keys named in ``_omit_when_default`` while they
    still hold their default value.

    The registry treats a published version as immutable and compares its
    stored JSON with what a client sends. Fields added after 2.0.0 must
    therefore not appear in the dump of a contract that does not use them,
    or re-publishing an unchanged 2.0.0 contract would be rejected.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = ()

    @model_serializer(mode="wrap")
    def _drop_unset_extras(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for name in self._omit_when_default:
            field = type(self).model_fields[name]
            key = field.alias if field.alias in data else name
            if key in data and getattr(self, name) == field.get_default(call_default_factory=True):
                del data[key]
        return data


# ─── Per-check failure level and violation limits ───────────────────────────

# Same order as on_breach's Literal["warn", "fail"]: typing caches Literal
# types regardless of order (Python 3.14), so a different order here would make
# the JSON Schema's enum order depend on which was built first.
OnFail = Literal["warn", "fail"]
"""What a failed check means for the run. ``fail`` (the default): the clause
is FAIL and the run a breach. ``warn``: the clause is WARN, reported but not a
breach. A check that cannot run is ERROR either way."""

_LIMIT_FIELDS = ("max_violations", "max_violation_percentage")


def _check_violation_limits(spec: Any, who: str, applies: bool, needs: str) -> None:
    """Refuse both limits at once, and a limit on a check that has no rows to count."""
    given = [f for f in _LIMIT_FIELDS if getattr(spec, f) is not None]
    if len(given) > 1:
        raise ValueError(f"{who}: set max_violations or max_violation_percentage, not both")
    if given and not applies:
        raise ValueError(
            f"{who}: {given[0]} limits the rows that fail {needs}, which is not set; "
            f"set {needs} or remove {given[0]}"
        )


def violation_limits(spec: Any) -> dict[str, int | float]:
    """The violation limit a check sets, as it goes into the clause's
    ``expected``: ``{"max_violations": 5}``, ``{"max_violation_percentage": 0.5}``
    or ``{}`` (no violating row allowed)."""
    return {f: getattr(spec, f) for f in _LIMIT_FIELDS if getattr(spec, f, None) is not None}


Classification = Literal["public", "confidential", "pii"]
"""How sensitive a column's values are. ``pii`` and ``confidential`` columns
are masked under ``redact: classified`` (see :mod:`akad.secrets`) and get no
sample values from ``akad infer``; ``public`` columns, like unclassified
ones, are shown."""


class ColumnSpec(_OmitUnsetExtras):
    """One column of the schema.

    ``on_fail`` applies to every check of the column (exists, type, nullable,
    allowed values); unset, the column follows ``schema.on_fail``.
    ``max_violations`` / ``max_violation_percentage`` let up to that many rows
    (or that share of all rows) hold a value outside ``allowed_values``.
    ``classification`` says how sensitive the column's values are (see
    :data:`Classification`); unset, the column is unclassified.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = ("timezone_aware", "on_fail", "classification", *_LIMIT_FIELDS)

    name:           str
    type:           ColumnType
    nullable:       bool = True
    description:    str | None = None
    allowed_values: list[str | int | float | bool] | None = None
    timezone_aware: bool | None = None
    on_fail:        OnFail | None = None
    max_violations:           int | None = Field(None, ge=0)
    max_violation_percentage: float | None = Field(None, ge=0, le=100, allow_inf_nan=False)
    classification: Classification | None = None

    @model_validator(mode="after")
    def _check_limits(self) -> ColumnSpec:
        _check_violation_limits(
            self, f"column {self.name!r}", self.allowed_values is not None, "allowed_values",
        )
        return self


class SchemaSpec(_OmitUnsetExtras):
    """``on_fail`` applies to the schema-wide checks (no extra columns, repeated
    column names) and is the default of every column that sets none."""

    _omit_when_default: ClassVar[tuple[str, ...]] = ("on_fail",)

    enforce_no_extra_columns: bool = False
    columns: list[ColumnSpec]
    on_fail: OnFail = "fail"

    def column_on_fail(self, column: ColumnSpec) -> OnFail:
        """The ``on_fail`` in effect for *column*: its own, else the schema's."""
        return column.on_fail or self.on_fail


class FreshnessSpec(_OmitUnsetExtras):
    _omit_when_default: ClassVar[tuple[str, ...]] = ("timezone", "max_future_skew_minutes", "unit", "on_fail")

    max_age_hours:           float
    check_column:            str | None = None
    timezone:                str | None = None
    max_future_skew_minutes: float = 5.0
    # Epoch unit of a numeric check_column (seconds, milliseconds, ...).
    unit:                    Literal["s", "ms", "us", "ns"] | None = None
    on_fail:                 OnFail = "fail"

    @model_validator(mode="after")
    def _unit_needs_check_column(self) -> FreshnessSpec:
        if self.unit is not None and self.check_column is None:
            raise ValueError("freshness.unit applies to check_column values; set check_column or remove unit")
        return self

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str | None:
        if v is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
                raise ValueError(f"Unknown IANA timezone: {v!r}") from exc
        return v


class VolumeSpec(_OmitUnsetExtras):
    _omit_when_default: ClassVar[tuple[str, ...]] = (
        "scope", "max_drop_percentage", "max_spike_percentage", "on_fail",
    )

    min_rows:             int | None = None
    max_rows:             int | None = None
    scope:                Literal["full", "filtered"] = "full"
    max_drop_percentage:  float | None = None
    max_spike_percentage: float | None = None
    on_fail:              OnFail = "fail"


#: The largest decimal precision a quality rule accepts (Arrow's decimal256).
MAX_DECIMAL_PRECISION = 76


class QualityRule(_OmitUnsetExtras):
    """The checks on the values of one column.

    Shares of rows (``max_null_percentage``, ``max_duplicate_percentage``),
    bounds (``min_value``, ``max_value``) and, since 3.4.0, row-level checks
    of each non-null value: ``pattern`` (an RE2 regular expression the whole
    value must match), ``min_length`` / ``max_length`` (in characters),
    ``unique`` (no non-null value repeats; NULLs are not compared, as in
    ``max_duplicate_percentage``) and ``precision`` / ``scale`` (the value
    fits ``DECIMAL(precision, scale)``: at most ``scale`` digits after the
    decimal point and ``precision - scale`` before it; ``scale`` alone limits
    the digits after the point only). NULL values are never violations here:
    ``max_null_percentage`` and ``schema`` ``nullable`` govern them.

    ``on_fail`` applies to every check of the entry (give a column two
    entries for two levels). ``max_violations`` / ``max_violation_percentage``
    let up to that many rows (or that share of all rows) fail each of
    ``min_value``, ``max_value``, ``pattern``, ``min_length``, ``max_length``
    and ``precision`` / ``scale``.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = (
        "on_fail", *_LIMIT_FIELDS, "pattern", "min_length", "max_length", "unique", "precision", "scale",
    )

    column:                   str
    max_null_percentage:      float | None = None
    max_duplicate_percentage: float | None = None
    min_value:                float | None = None
    max_value:                float | None = None
    pattern:                  str | None = None
    min_length:               int | None = Field(None, ge=0)
    max_length:               int | None = Field(None, ge=0)
    unique:                   bool = False
    precision:                int | None = Field(None, ge=1, le=MAX_DECIMAL_PRECISION)
    scale:                    int | None = Field(None, ge=0, le=MAX_DECIMAL_PRECISION)
    on_fail:                  OnFail = "fail"
    max_violations:           int | None = Field(None, ge=0)
    max_violation_percentage: float | None = Field(None, ge=0, le=100, allow_inf_nan=False)

    @field_validator("pattern")
    @classmethod
    def _check_pattern(cls, v: str | None) -> str | None:
        if v is not None:
            from akad.rules.regex import check_pattern

            check_pattern(v)
        return v

    @property
    def has_row_checks(self) -> bool:
        """True if the entry sets a check that counts violating rows (the
        checks ``max_violations`` / ``max_violation_percentage`` apply to)."""
        return any(
            v is not None
            for v in (self.min_value, self.max_value, self.pattern, self.min_length, self.max_length, self.scale)
        )

    @model_validator(mode="after")
    def _check_limits(self) -> QualityRule:
        who = f"quality rule on {self.column!r}"
        _check_violation_limits(
            self, who, self.has_row_checks,
            "one of min_value, max_value, pattern, min_length, max_length, scale",
        )
        if self.min_length is not None and self.max_length is not None and self.min_length > self.max_length:
            raise ValueError(f"{who}: min_length ({self.min_length}) is greater than max_length ({self.max_length})")
        if self.precision is not None:
            if self.scale is None:
                raise ValueError(
                    f"{who}: precision needs scale (the number of digits after the decimal point); "
                    "write scale: 0 for whole numbers"
                )
            if self.scale > self.precision:
                raise ValueError(f"{who}: scale ({self.scale}) is greater than precision ({self.precision})")
        return self


# ─── Distribution checks: statistics of a whole column ───────────────────────

PSI_EPSILON = 1e-4
"""The smallest proportion PSI uses: an expected or observed bin share below
it (an empty bin) counts as this value, so ``ln(actual / expected)`` stays finite."""

PROPORTION_TOLERANCE = 1e-3
"""How far the proportions of a PSI reference may sum from 1 (0.1 percentage
point), so that hand-rounded proportions such as 0.333/0.333/0.334 load."""

_QUANTILE_KEY = re.compile(r"p(100|[0-9]{1,2}(\.[0-9]+)?)")


def quantile_level(key: str) -> float:
    """The quantile a ``quantiles`` key names: ``p95`` is 0.95, ``p99.9`` is 0.999."""
    return float(key[1:]) / 100


class StatBounds(_ContractModel):
    """Inclusive bounds on one statistic: ``{min: 10, max: 20}``. At least
    one is required; both are finite numbers."""

    min: float | None = Field(None, allow_inf_nan=False)
    max: float | None = Field(None, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check(self) -> StatBounds:
        if self.min is None and self.max is None:
            raise ValueError("give min, max or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"min ({self.min}) is greater than max ({self.max})")
        return self

    def as_expected(self) -> dict[str, float]:
        """The bounds as they go into a clause's ``expected``."""
        return {k: v for k, v in (("min", self.min), ("max", self.max)) if v is not None}


class PsiSpec(_ContractModel):
    """Population stability index of a column against a reference distribution.

    The reference is numeric bins (``edges``, strictly increasing, ``.inf``
    and ``-.inf`` allowed; bin i holds ``edges[i] <= v < edges[i+1]`` and
    the last bin also its right edge) or ``categories``, each with its
    expected share in ``proportions``. ``reference`` names a JSON or YAML
    file holding the same keys; :func:`akad.load_contract` reads it
    (relative to the contract) and fills in the bins, so the model always
    carries them. The check passes while PSI is at most ``max_psi``.
    """

    max_psi:     float = Field(gt=0, allow_inf_nan=False)
    edges:       list[float] | None = None
    categories:  list[str | int | float | bool] | None = None
    proportions: list[float] | None = None
    reference:   str | None = None

    @model_validator(mode="after")
    def _check(self) -> PsiSpec:
        if self.edges is None and self.categories is None:
            if self.reference is not None:
                raise ValueError(
                    "reference is read by akad.load_contract from a file next to the contract; a contract "
                    "built from a Python dict must give edges (or categories) and proportions inline"
                )
            raise ValueError("give edges or categories, with proportions, or a reference file")
        if self.edges is not None and self.categories is not None:
            raise ValueError("give edges or categories, not both")
        if self.proportions is None:
            raise ValueError("proportions is required: the expected share of each bin")
        bins = self._check_bins()
        if len(self.proportions) != bins:
            raise ValueError(f"{bins} bin(s) need {bins} proportions, got {len(self.proportions)}")
        if any(not (0 <= p <= 1) for p in self.proportions):
            raise ValueError("every proportion must be between 0 and 1")
        total = sum(self.proportions)
        if abs(total - 1) > PROPORTION_TOLERANCE:
            raise ValueError(f"proportions must sum to 1 (within {PROPORTION_TOLERANCE}), they sum to {total:g}")
        return self

    def _check_bins(self) -> int:
        """The number of bins, after checking the edges or categories."""
        if self.edges is not None:
            if len(self.edges) < 2:
                raise ValueError("edges needs at least two values (one bin)")
            if any(e != e for e in self.edges):
                raise ValueError("edges must not hold NaN")
            if any(b <= a for a, b in zip(self.edges, self.edges[1:], strict=False)):
                raise ValueError(f"edges must be strictly increasing, got {self.edges}")
            return len(self.edges) - 1
        if not self.categories:
            raise ValueError("categories needs at least one value")
        if any(isinstance(c, float) and c != c for c in self.categories):
            raise ValueError("categories must not hold NaN; NULL values are left out of PSI")
        keys = [(type(c).__name__, c) for c in self.categories]
        if len(set(keys)) != len(keys):
            raise ValueError("categories repeats a value")
        return len(self.categories)


class DistributionCheck(_OmitUnsetExtras):
    """Statistics of one column, each with inclusive bounds.

    Statistics ignore NULLs (and NaN), as SQL aggregates do. ``stddev`` is
    the sample standard deviation (n - 1). ``quantiles`` are interpolated
    linearly between the two nearest values (numpy's default, DuckDB's
    ``quantile_cont``). ``distinct_ratio`` is distinct non-null values over
    non-null values. A column without non-null values has no statistic: every
    check of the entry fails. ``on_fail`` applies to every check of the entry.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = (
        "on_fail", "mean", "stddev", "quantiles", "distinct_count", "distinct_ratio", "sum", "psi",
    )

    column:         str
    on_fail:        OnFail = "fail"
    mean:           StatBounds | None = None
    stddev:         StatBounds | None = None
    quantiles:      dict[str, StatBounds] | None = None
    distinct_count: StatBounds | None = None
    distinct_ratio: StatBounds | None = None
    sum:            StatBounds | None = None
    psi:            PsiSpec | None = None

    @model_validator(mode="after")
    def _check(self) -> DistributionCheck:
        who = f"distribution check on {self.column!r}"
        checks = ("mean", "stddev", "quantiles", "distinct_count", "distinct_ratio", "sum", "psi")
        if all(getattr(self, name) is None for name in checks):
            raise ValueError(f"{who}: give at least one of {', '.join(checks)}")
        if self.quantiles is not None:
            if not self.quantiles:
                raise ValueError(f"{who}: quantiles needs at least one entry, such as p50")
            bad = [k for k in self.quantiles if not _QUANTILE_KEY.fullmatch(k)]
            if bad:
                raise ValueError(f"{who}: quantile keys are p0 to p100 (p50, p95, p99.9), got {bad}")
        for name in ("stddev", "distinct_count"):
            bounds = getattr(self, name)
            if bounds is not None and any(v < 0 for v in bounds.as_expected().values()):
                raise ValueError(f"{who}: {name} bounds cannot be negative")
        ratio = self.distinct_ratio
        if ratio is not None and any(not 0 <= v <= 1 for v in ratio.as_expected().values()):
            raise ValueError(f"{who}: distinct_ratio bounds lie between 0 and 1")
        return self


# ─── Rule metadata shared by every rule type ─────────────────────────────────

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _check_identifiers(names: list[str], what: str) -> None:
    for name in names:
        if not _IDENTIFIER.fullmatch(name):
            raise ValueError(f"{what}: {name!r} is not a valid column or dataset name")


class SourceStatus(StrEnum):
    """How well the link between a rule and its source clause is evidenced."""

    VERIFIED       = "VERIFIED"        # clause text read in the primary document
    SECONDARY      = "SECONDARY"       # read in a secondary source
    UNVERIFIED_NUM = "UNVERIFIED-NUM"  # clause exists, its number is unconfirmed
    INFERRED       = "INFERRED"        # no clause: a precondition or consequence


class RuleSource(_ContractModel):
    """The regulatory clause a rule enforces. Copied into the clause result."""

    doc:          str
    ref:          str | None = None
    clause:       str | None = None
    status:       SourceStatus
    version_date: dt.date | None = None
    quote_sha256: str | None = None


class ToleranceSpec(_ContractModel):
    """How strictly the comparisons of a rule are read.

    ``round``: both sides of each comparison are rounded to this many decimal
    places first. ``abs``: the largest difference that still counts as equal
    (and the slack given to ``<=`` and ``>=``); a finite number, so ``.inf``
    and ``.nan`` are rejected.
    """

    abs:   float = Field(0.0, ge=0, allow_inf_nan=False)
    round: int | None = Field(None, ge=0, le=10)


class RuleMeta(_OmitUnsetExtras):
    """Fields every rule type accepts.

    ``severity`` is about rows: a ``soft`` rule lets rows be exempted through
    ``override_column``. ``on_fail`` is about the run: ``warn`` reports a
    violated rule as WARN instead of FAIL, so it does not make a breach.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = ("on_fail",)

    name:            str
    description:     str | None = None
    source:          RuleSource | list[RuleSource] | None = None
    severity:        Literal["hard", "soft"] = "hard"
    override_column: str | None = None
    effective_from:  dt.date | None = None
    effective_to:    dt.date | None = None
    tolerance:       ToleranceSpec | None = None
    on_fail:         OnFail = "fail"

    @model_validator(mode="after")
    def _check_meta(self) -> RuleMeta:
        if self.override_column is not None:
            _check_identifiers([self.override_column], f"rule {self.name!r}: override_column")
            if self.severity != "soft":
                raise ValueError(f"rule {self.name!r}: override_column needs severity: soft")
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ValueError(f"rule {self.name!r}: effective_to is before effective_from")
        return self

    @property
    def sources(self) -> list[RuleSource]:
        if self.source is None:
            return []
        return self.source if isinstance(self.source, list) else [self.source]


def _expr(rule: str, field: str, text: str | None) -> None:
    """Reject an expression outside the whitelist grammar when the contract loads."""
    if text is None:
        return
    try:
        check_expression(text)
    except ValueError as exc:
        raise ValueError(f"rule {rule!r}: {field}: {exc}") from exc
    except (RecursionError, MemoryError) as exc:
        # check_expression caps length and depth, so this is a last line of defence.
        raise ValueError(f"rule {rule!r}: {field}: the expression is too large to check") from exc


class BusinessRule(RuleMeta):
    """A row-level rule, evaluated by pandas so that it runs without DuckDB.

    The expression is checked against the grammar of
    :mod:`akad.rules.business_expr` when the contract loads. NULL is read as
    in ``row_rules`` (a NULL assertion is a violation). New contracts that can
    use DuckDB may prefer :class:`RowRule` (``row_rules``): it can round and
    has the calendar functions.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = (
        "source", "severity", "override_column", "effective_from", "effective_to", "tolerance", "key",
        "on_fail", *_LIMIT_FIELDS,
    )

    expression:  str
    # Columns that identify a row. When set, the clause result lists the
    # violating rows by these columns (``violating_keys``); unset, it gives a
    # count only, as before. Evaluated on pandas, so any column name works.
    key:         list[str] | None = None
    # Violating rows the rule tolerates: a count, or a share of the rows checked.
    max_violations:           int | None = Field(None, ge=0)
    max_violation_percentage: float | None = Field(None, ge=0, le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check_key(self) -> BusinessRule:
        _check_violation_limits(self, f"rule {self.name!r}", True, "")
        try:
            check_business_expression(self.expression)
        except ValueError as exc:
            raise ValueError(f"rule {self.name!r}: expression: {exc}") from exc
        except (RecursionError, MemoryError) as exc:
            raise ValueError(f"rule {self.name!r}: expression: the expression is too large to check") from exc
        if self.key is not None:
            if not self.key:
                raise ValueError(f"rule {self.name!r}: key needs at least one column")
            if any(not column.strip() for column in self.key):
                raise ValueError(f"rule {self.name!r}: key has an empty column name")
            if len(set(self.key)) != len(self.key):
                raise ValueError(f"rule {self.name!r}: key repeats a column")
        return self


# ─── Multi-row, multi-table and multi-period rules ───────────────────────────

class MeasureSpec(_ContractModel):
    """One aggregate over a column, with an optional row filter.

    Exactly one of sum / count / min / max names the column, for example
    ``{sum: amount, where: "account == 'ECL_S3'"}``. ``count: "*"`` counts rows.

    NULL values are skipped. If every selected row holds NULL, a sum, min or
    max is NULL (so the assertion fails), not 0; ``null_as_zero: true`` counts
    NULL values as 0 instead. A sum over no rows is 0; a min or max over no
    rows is NULL. ``count`` is never NULL.
    """

    sum:          str | None = None
    count:        str | None = None
    min:          str | None = None
    max:          str | None = None
    where:        str | None = None
    null_as_zero: bool = False

    @model_validator(mode="after")
    def _one_function(self) -> MeasureSpec:
        given = [f for f in ("sum", "count", "min", "max") if getattr(self, f) is not None]
        if len(given) != 1:
            raise ValueError("a measure needs exactly one of sum, count, min, max")
        if not (self.function == "count" and self.column == "*"):
            _check_identifiers([self.column], "measure column")
        if self.null_as_zero and self.function == "count":
            raise ValueError("null_as_zero applies to sum, min and max; count already skips NULL values")
        _expr("measure", "where", self.where)
        return self

    @property
    def function(self) -> str:
        return next(f for f in ("sum", "count", "min", "max") if getattr(self, f) is not None)

    @property
    def column(self) -> str:
        return str(getattr(self, self.function))


def _check_measure_names(rule: str, measures: dict[str, MeasureSpec]) -> None:
    _check_identifiers(list(measures), f"rule {rule!r}: measure name")


class RowRule(RuleMeta):
    """A rule on each row of one dataset.

    ``where`` selects the rows the rule applies to (a guard: NULL selects
    nothing) and ``expect`` must hold on each of them (an assertion: NULL is a
    violation). Both use the rule expression language, so ``tolerance``,
    ``round()``, soft overrides and effective dates work as in the other
    sections. The violating rows are reported by ``key``, by default the key
    that ``periods.keys`` declares for the dataset plus the period column; a
    dataset without one is reported by row number.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = ("on_fail", *_LIMIT_FIELDS)

    dataset: str = "snapshot"
    where:   str | None = None
    expect:  str
    key:     list[str] | None = None
    # Violating rows the rule tolerates: a count, or a share of the rows
    # that ``where`` selects in the batch.
    max_violations:           int | None = Field(None, ge=0)
    max_violation_percentage: float | None = Field(None, ge=0, le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check(self) -> RowRule:
        who = f"rule {self.name!r}"
        _check_violation_limits(self, who, True, "")
        _check_identifiers([self.dataset, *(self.key or [])], who)
        if self.key is not None and not self.key:
            raise ValueError(f"{who}: key needs at least one column")
        _expr(self.name, "where", self.where)
        _expr(self.name, "expect", self.expect)
        return self


class AggregateRule(RuleMeta):
    """A rule over groups of rows of one dataset.

    Either ``measures`` plus ``expect`` (an assertion over the named measures
    of each group), or ``unique`` (a compound key that must not repeat).
    """

    dataset:  str = "snapshot"
    group_by: list[str] = []
    measures: dict[str, MeasureSpec] = {}
    expect:   str | None = None
    unique:   list[str] | None = None

    @model_validator(mode="after")
    def _check(self) -> AggregateRule:
        if self.unique is not None:
            if self.measures or self.expect or self.group_by:
                raise ValueError(f"rule {self.name!r}: unique cannot be combined with measures, expect or group_by")
            if not self.unique:
                raise ValueError(f"rule {self.name!r}: unique needs at least one column")
            _check_identifiers(self.unique, f"rule {self.name!r}: unique")
        elif not (self.measures and self.expect):
            raise ValueError(f"rule {self.name!r}: give measures and expect, or unique")
        _check_identifiers([self.dataset, *self.group_by], f"rule {self.name!r}")
        _check_measure_names(self.name, self.measures)
        _expr(self.name, "expect", self.expect)
        return self


class ReconciliationSide(_ContractModel):
    """One dataset taking part in a reconciliation rule."""

    dataset:  str
    where:    str | None = None
    measure:  MeasureSpec | None = None        # kind: equal
    measures: dict[str, MeasureSpec] = {}      # kind: compare

    @model_validator(mode="after")
    def _check(self) -> ReconciliationSide:
        _check_identifiers([self.dataset], "dataset")
        _check_identifiers(list(self.measures), "measure name")
        _expr("side", "where", self.where)
        return self


class LookupSpec(_ContractModel):
    """Measures computed for each left row from the matching rows of another dataset."""

    name:        str
    dataset:     str
    on:          list[str]
    where:       str | None = None
    match_where: str | None = None
    measures:    dict[str, MeasureSpec]

    @model_validator(mode="after")
    def _check(self) -> LookupSpec:
        _check_identifiers([self.name, self.dataset, *self.on, *self.measures], f"lookup {self.name!r}")
        if not self.on or not self.measures:
            raise ValueError(f"lookup {self.name!r}: on and measures are required")
        _expr(f"lookup {self.name}", "where", self.where)
        _expr(f"lookup {self.name}", "match_where", self.match_where)
        return self


class ReconciliationRule(RuleMeta):
    """A rule that relates two or more datasets.

    - ``equal``: one measure on each side, equal for every ``by`` key.
    - ``compare``: named measures on each side and a free ``expect`` over them.
    - ``exists``: every selected left row has a matching right row.
    - ``not_exists``: no selected left row has a matching right row.
    - ``lookup``: per-row measures from other datasets, used in ``expect``.
    """

    kind:        Literal["equal", "compare", "exists", "not_exists", "lookup"]
    left:        ReconciliationSide | None = None
    right:       ReconciliationSide | None = None
    sides:       dict[str, ReconciliationSide] = {}
    by:          list[str] = []
    on:          list[str] = []
    match_where: str | None = None
    lookups:     list[LookupSpec] = []
    expect:      str | None = None
    missing:     Literal["zero", "violation"] = "zero"

    def _missing_fields(self) -> str | None:
        """What this kind of rule still needs, or None if it is complete."""
        if self.kind == "equal":
            if not (self.left and self.right and self.left.measure and self.right.measure):
                return "needs left and right, each with one measure"
        elif self.kind == "compare":
            if len(self.sides) < 2 or not self.expect:
                return "needs at least two sides and expect"
            if any(not side.measures for side in self.sides.values()):
                return "every side needs measures"
        elif self.kind in ("exists", "not_exists"):
            if not (self.left and self.right and self.on):
                return "needs left, right and on"
        elif not (self.left and self.lookups and self.expect):
            return "needs left, lookups and expect"
        return None

    @model_validator(mode="after")
    def _check(self) -> ReconciliationRule:
        who = f"rule {self.name!r} (kind: {self.kind})"
        problem = self._missing_fields()
        if problem:
            raise ValueError(f"{who}: {problem}")
        if self.kind in ("equal", "compare") and self.override_column:
            raise ValueError(f"{who}: override_column applies to rows, not to totals")
        if len({lk.name for lk in self.lookups}) != len(self.lookups):
            raise ValueError(f"{who}: lookup names must be unique")
        _check_identifiers([*self.by, *self.on, *self.sides], who)
        _expr(self.name, "match_where", self.match_where)
        _expr(self.name, "expect", self.expect)
        return self


class RowFilter(_ContractModel):
    where: str | None = None

    @model_validator(mode="after")
    def _check(self) -> RowFilter:
        _expr("filter", "where", self.where)
        return self


class TemporalRule(RuleMeta):
    """A rule over the months of one entity.

    - ``continuity``: an entity whose row in month t-1 satisfies
      ``when_previous`` has a row in month t.
    - ``compare_previous``: ``expect`` over the current row (``cur.``) and the
      row of the same key one month earlier (``prev.``).
    - ``max_run``: ``cond`` holds for at most ``max`` consecutive months.
    """

    kind:          Literal["continuity", "compare_previous", "max_run"]
    dataset:       str = "snapshot"
    key:           list[str] | None = None   # default: periods.keys[dataset]
    when_previous: str | None = None
    current:       RowFilter | None = None
    previous:      RowFilter | None = None
    expect:        str | None = None
    cond:          str | None = None
    max:           int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _check(self) -> TemporalRule:
        who = f"rule {self.name!r} (kind: {self.kind})"
        if self.kind == "compare_previous" and not self.expect:
            raise ValueError(f"{who}: needs expect")
        if self.kind == "max_run" and (self.cond is None or self.max is None):
            raise ValueError(f"{who}: needs cond and max")
        _check_identifiers([self.dataset, *(self.key or [])], who)
        for field in ("when_previous", "expect", "cond"):
            _expr(self.name, field, getattr(self, field))
        return self


class ExistsSpec(_ContractModel):
    """A matching row in another dataset (used as a guard of a transition)."""

    dataset:     str
    on:          list[str]
    where:       str | None = None
    match_where: str | None = None

    @model_validator(mode="after")
    def _check(self) -> ExistsSpec:
        _check_identifiers([self.dataset, *self.on], "when_exists")
        if not self.on:
            raise ValueError("when_exists: on is required")
        _expr("when_exists", "where", self.where)
        _expr("when_exists", "match_where", self.match_where)
        return self


class RunSpec(_ContractModel):
    cond: str
    min:  int = Field(ge=1)

    @model_validator(mode="after")
    def _check(self) -> RunSpec:
        _expr("requires_run", "cond", self.cond)
        return self


class TransitionRule(RuleMeta):
    """A rule on the change of a state column between consecutive months.

    The change ``from`` -> ``to`` (guarded by ``when`` and ``when_exists``) is
    forbidden (``forbid``), or allowed only if ``requires`` holds on the later
    row and/or ``requires_run.cond`` has held for ``min`` consecutive months
    ending in the month of the change. ``allowed_transitions`` instead lists
    every permitted change; an empty list makes the column immutable.

    ``from``, ``to`` and the states in ``allowed_transitions`` may be ``null``
    (a missing state). NULL to NULL is not a change.
    """

    dataset:             str = "snapshot"
    state:               str
    from_:               bool | int | str | None = Field(None, alias="from")
    to:                  bool | int | str | None = None
    when:                str | None = None
    when_exists:         ExistsSpec | None = None
    forbid:              bool = False
    requires:            str | None = None
    requires_run:        RunSpec | None = None
    allowed_transitions: list[tuple[bool | int | str | None, bool | int | str | None]] | None = None

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _check(self) -> TransitionRule:
        who = f"rule {self.name!r}"
        asserts = self.forbid or self.requires is not None or self.requires_run is not None
        # `from: null` is a transition from NULL, so "given" is not "not None".
        given = {"from_", "to"} & self.model_fields_set
        if self.allowed_transitions is not None:
            if asserts or given:
                raise ValueError(f"{who}: allowed_transitions cannot be combined with from/to conditions")
        else:
            if len(given) < 2:
                raise ValueError(f"{who}: needs from and to (or allowed_transitions); write null for a missing state")
            if not asserts:
                raise ValueError(f"{who}: needs forbid, requires or requires_run")
        _check_identifiers([self.dataset, self.state], who)
        _expr(self.name, "when", self.when)
        _expr(self.name, "requires", self.requires)
        return self


class PeriodsSpec(_OmitUnsetExtras):
    """Which column holds the reporting period, how long a period is
    (``grain``: a day, an ISO week starting on Monday, a calendar month,
    quarter or year), and the entity key of each dataset that has one. The
    periods of a run are given at run time.

    ``on_missing`` says what it means when a requested period has no rows.
    Unset, the run fails if none of them has rows and warns if some have none."""

    _omit_when_default: ClassVar[tuple[str, ...]] = ("on_missing",)

    column: str = "period"
    grain:  Literal["day", "week", "month", "quarter", "year"] = "month"
    keys:   dict[str, list[str]] = {}
    on_missing: Literal["fail", "warn", "ignore"] | None = None

    @model_validator(mode="after")
    def _check(self) -> PeriodsSpec:
        _check_identifiers([self.column, *self.keys, *(c for cols in self.keys.values() for c in cols)], "periods")
        return self


class ConsumerSpec(_ContractModel):
    team:          str
    email:         str


class OwnerSpec(_ContractModel):
    team:  str
    email: str


_SEMVER_RE = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$"


class MetadataSpec(_ContractModel):
    name:        str
    version:     str = Field(pattern=_SEMVER_RE)
    description: str | None = None
    owner:       OwnerSpec
    tags:        list[str] = []


class DatasetSpec(_OmitUnsetExtras):
    _omit_when_default: ClassVar[tuple[str, ...]] = (
        "catalog_name", "catalog_properties", "where", "on_schema_drift",
    )

    format:             str
    location:           str | None = None
    table_name:         str | None = None
    connection_string:  str | None = None
    partition_column:   str | None = None
    catalog_name:       str | None = None
    catalog_properties: dict[str, Any] | None = None
    # format: sql only: the rows to read, in the rule expression language
    # (compiled with bound parameters, see akad.readers.sql_filter)
    where:              str | None = None

    # format: parquet only: what it means when the files of a directory have
    # different schemas (akad.file_schemas). Unset means fail.
    on_schema_drift:    Literal["fail", "warn", "ignore"] | None = None

    @model_validator(mode="after")
    def _check_schema_drift(self) -> DatasetSpec:
        if self.on_schema_drift is not None and self.format.strip().lower() != "parquet":
            raise ValueError(f"on_schema_drift is supported for format: parquet only, not {self.format!r}; remove it")
        return self

    @model_validator(mode="after")
    def _check_where(self) -> DatasetSpec:
        if self.where is None:
            return self
        if self.format.strip().lower() != "sql":
            raise ValueError(
                f"where is supported for format: sql only, not {self.format!r}; "
                "remove it (the periods of a run select the rows of a Parquet dataset)"
            )
        from akad.readers.sql_filter import check_where

        try:
            check_where(self.where)
        except ExpressionError as exc:
            raise ValueError(f"where: {exc}") from exc
        return self

    @field_validator("format")
    @classmethod
    def _validate_format(cls, v: str) -> str:
        from akad.readers.registry import registered_formats

        if v not in registered_formats():
            raise ValueError(
                f"Unsupported dataset format {v!r}; registered formats: {', '.join(registered_formats())}"
            )
        return v


class CustomCheckSpec(_OmitUnsetExtras):
    """One entry of ``custom_checks``: a check written in Python and named
    by its registered ``type`` (see :mod:`akad.checks`). A contract holds no
    code, only the type and its parameters.

    ``name`` is the clause target and the entry's identity in ``akad diff``
    (default: the type). ``on_fail`` works as for the built-in checks. Every
    other key is a parameter, validated by the check's ``Params`` model when
    the contract loads: an unknown type or a bad parameter is a load error.
    """

    _omit_when_default: ClassVar[tuple[str, ...]] = ("name", "on_fail")

    type:    str
    name:    str | None = None
    on_fail: OnFail = "fail"

    model_config = {"extra": "allow"}

    _check_class: Any = PrivateAttr(default=None)
    _params:      Any = PrivateAttr(default=None)

    @classmethod
    def _unknown_keys(cls, data: dict[Any, Any]) -> list[str]:  # noqa: ARG003
        # Every other key is a parameter: the check's Params model judges it.
        return []

    @model_validator(mode="after")
    def _check_plugin(self) -> CustomCheckSpec:
        from pydantic import ValidationError

        from akad.checks import get_check
        from akad.contract_errors import format_validation_error

        if self.name is not None and not self.name.strip():
            raise ValueError("custom check: name must not be empty; remove it to use the type")
        check_class = get_check(self.type)
        try:
            params = check_class.Params.model_validate(self.params)
        except ValidationError as exc:
            problems = "; ".join(format_validation_error(exc))
            raise ValueError(f"custom check {self.check_id!r} (type: {self.type}): {problems}") from exc
        self._check_class, self._params = check_class, params
        return self

    @property
    def check_id(self) -> str:
        """The entry's name, or its type when it has none."""
        return self.name or self.type

    @property
    def params(self) -> dict[str, Any]:
        """The parameters as the contract gives them (every key but type, name and on_fail)."""
        return dict(self.model_extra or {})

    def check(self) -> Any:
        """A new instance of the entry's :class:`akad.checks.CustomCheck` with its validated parameters."""
        if self._check_class is None:   # built without validation (model_construct)
            from akad.checks import get_check

            self._check_class = get_check(self.type)
            self._params = self._check_class.Params.model_validate(self.params)
        return self._check_class(self._params, check_type=self.type, name=self.check_id)


PRIMARY_ALIAS = "snapshot"


class DataContract(_OmitUnsetExtras):
    _omit_when_default: ClassVar[tuple[str, ...]] = (
        "on_error", "compatibility", "distribution", "datasets", "periods", "row_rules",
        "aggregate_rules", "reconciliation_rules", "temporal_rules", "transition_rules", "custom_checks",
    )

    api_version:    Literal["datacontract/v1"]      = Field(alias="apiVersion")
    kind:           Literal["DataContract"]
    metadata:       MetadataSpec
    dataset:        DatasetSpec
    on_breach:      Literal["warn", "fail"]         = "warn"
    on_error:       Literal["warn", "fail"] | None  = None
    # Which schema changes `akad diff` accepts between versions (see akad.differ).
    compatibility:  Literal["backward", "forward", "full", "none"] = "none"
    consumers:      list[ConsumerSpec]            = []
    schema_:        SchemaSpec | None             = Field(None, alias="schema")
    freshness:      FreshnessSpec | None          = None
    volume:         VolumeSpec | None             = None
    quality:        list[QualityRule]             = []
    # Statistics of whole columns (mean, quantiles, PSI ...): see DistributionCheck.
    distribution:   list[DistributionCheck]       = []
    business_rules: list[BusinessRule]            = []

    # `dataset` is the primary dataset, known to rules as "snapshot".
    # `datasets` names any further ones.
    datasets:             dict[str, DatasetSpec]   = {}
    periods:              PeriodsSpec | None       = None
    row_rules:            list[RowRule]            = []
    aggregate_rules:      list[AggregateRule]      = []
    reconciliation_rules: list[ReconciliationRule] = []
    temporal_rules:       list[TemporalRule]       = []
    transition_rules:     list[TransitionRule]     = []

    # Checks written in Python, named by their registered type (akad.checks).
    custom_checks:        list[CustomCheckSpec]    = []

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _check_rule_sections(self) -> DataContract:
        _check_identifiers(list(self.datasets), "datasets")
        if PRIMARY_ALIAS in self.datasets:
            raise ValueError(f"datasets: {PRIMARY_ALIAS!r} is the name of the primary dataset")
        seen: dict[str, str] = {}
        repeated: set[str] = set()
        for section, rule in self.all_rules:
            if rule.name in seen:
                repeated.add(f"{rule.name!r} ({seen[rule.name]}, {section})")
            seen.setdefault(rule.name, section)
        if repeated:
            raise ValueError(
                f"rule names must be unique across business_rules and the rule sections, "
                f"repeated: {', '.join(sorted(repeated))}. Rename one of each pair"
            )
        names = [c.name for c in self.custom_checks if c.name is not None]
        twice = sorted({n for n in names if names.count(n) > 1})
        if twice:
            raise ValueError(f"custom_checks: names must be unique, repeated: {', '.join(map(repr, twice))}")
        return self

    @property
    def context_rules(self) -> list[RuleMeta]:
        """The rules that run in the rule context (SQL), in evaluation order."""
        return [
            *self.row_rules, *self.aggregate_rules, *self.reconciliation_rules,
            *self.temporal_rules, *self.transition_rules,
        ]

    @property
    def all_rules(self) -> list[tuple[str, RuleMeta]]:
        """Every rule with the name of its contract section."""
        return [
            *(("business_rules", r) for r in self.business_rules),
            *(("row_rules", r) for r in self.row_rules),
            *(("aggregate_rules", r) for r in self.aggregate_rules),
            *(("reconciliation_rules", r) for r in self.reconciliation_rules),
            *(("temporal_rules", r) for r in self.temporal_rules),
            *(("transition_rules", r) for r in self.transition_rules),
        ]
