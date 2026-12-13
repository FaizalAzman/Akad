"""Custom checks: checks a contract names in ``custom_checks``, written in Python.

A contract never holds code. It names a check by its registered type and
gives its parameters::

    custom_checks:
      - type: iban_valid          # a registered check type
        name: account_iban        # optional; the clause target (default: the type)
        on_fail: warn             # optional, as for the built-in checks
        column: account_iban      # parameters, validated by the check's Params model

A check type is registered in one of two ways:

- in the process, with :func:`register_check` (``akad.register_check("iban_valid", IbanValid)``);
- by an installed package, with an entry point in the ``akad.checks`` group::

      [project.entry-points."akad.checks"]
      iban_valid = "my_checks.iban:IbanValid"

  Entry points are loaded lazily, one by one, and only for a type a
  contract names. A type registered with :func:`register_check` wins over an
  entry point of the same name.

A check is a subclass of :class:`CustomCheck`. Its ``Params`` model (a
subclass of :class:`CheckParams`) validates the parameters when the
contract loads, so a typo or a wrong value is a ``ContractLoadError``, not a
failure at run time. Its :meth:`CustomCheck.run` receives a
:class:`CheckData` and returns one or more :class:`~akad.models.result.ClauseResult`.

Isolation: whatever a check does at run time, the run goes on. An exception
in it, or a return value that is not a well-formed clause result, becomes an
``ERROR`` clause of type ``custom.<type>`` (see :func:`run_custom_check`).
"""
from __future__ import annotations

import importlib.metadata
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

import pandas as pd
import pyarrow as pa
from pydantic import BaseModel, ConfigDict

from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail

if TYPE_CHECKING:
    from akad.models.contract import CustomCheckSpec, DataContract

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "akad.checks"
"""The entry point group installed packages register check types in."""

CLAUSE_TYPE_PREFIX = "custom."
"""Every clause of a custom check has the type ``custom.<type>`` (or ``custom.<type>.<sub>``)."""

RESERVED_KEYS = frozenset({"type", "name", "on_fail"})
"""Keys of a ``custom_checks`` item that Akad reads itself; every other key is a parameter."""

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")


class CheckParams(BaseModel):
    """Base of a check's ``Params`` model. Unknown parameters are refused
    (``extra="forbid"``), so a typo in a contract fails at load time.

    A field named ``columns`` (a list of column names) tells Akad which
    columns of the primary dataset the check reads; see
    :meth:`CustomCheck.required_columns`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True)
class CheckData:
    """What a custom check sees.

    *df* holds the rows the row-level checks check (the batch, when the run
    gives ``periods``) as a pandas DataFrame. It has at least the columns
    the check declares (:meth:`CustomCheck.required_columns`); every column
    if it declares none. Treat it as read-only.

    *table* is the primary dataset as a PyArrow table when the data reached
    Akad as Arrow (a Parquet read, Arrow or Polars input), else None. It
    holds the rows read, before the batch of ``periods`` is selected.

    *contract* is the whole contract; *reader_last_modified* the dataset's
    modification time (epoch seconds) if the reader knows it.
    """

    df: pd.DataFrame
    contract: DataContract
    table: pa.Table | None = None
    reader_last_modified: float | None = None


class CustomCheck(ABC):
    """Base class of a custom check.

    Subclasses set ``Params`` (a :class:`CheckParams` subclass; the default
    takes no parameters) and implement :meth:`run`. Akad creates instances
    with the validated parameters, possibly several per run (the read plan
    asks :meth:`required_columns`), so keep ``__init__`` cheap and keep no
    state between runs.

    Example::

        class MinRowsParams(CheckParams):
            min_rows: int

        class MinRows(CustomCheck):
            Params = MinRowsParams
            columns = ()          # reads no column

            def run(self, data):
                rows = len(data.df)
                return self.result(
                    rows >= self.params.min_rows,
                    expected={"min_rows": self.params.min_rows},
                    observed={"rows": rows},
                    message=f"{rows} rows, fewer than {self.params.min_rows}",
                )
    """

    Params: ClassVar[type[CheckParams]] = CheckParams
    columns: ClassVar[Sequence[str] | None] = None
    """The columns of the primary dataset the check reads, if it always
    reads the same ones. None (the default): every column is read, unless
    the parameters declare ``columns``."""

    def __init__(self, params: CheckParams, *, check_type: str, name: str) -> None:
        self.params = params
        self.check_type = check_type
        self.name = name

    @property
    def clause_type(self) -> str:
        """``custom.<type>``: the clause type of this check's results."""
        return f"{CLAUSE_TYPE_PREFIX}{self.check_type}"

    def required_columns(self) -> set[str] | None:
        """The columns of the primary dataset the check reads, or None for
        every column. By default: the ``columns`` parameter if ``Params``
        has one and it is set, else the ``columns`` class attribute.
        Override it when the columns depend on other parameters. A check
        that declares nothing gets every column (fail safe)."""
        declared = getattr(self.params, "columns", None)
        if declared is None:
            declared = type(self).columns
        if declared is None:
            return None
        if isinstance(declared, str):
            return {declared}
        return {str(c) for c in declared}

    @abstractmethod
    def run(self, data: CheckData) -> ClauseResult | Iterable[ClauseResult]:
        """Check *data* and return one or more clause results.

        Put JSON objects (dicts) in ``expected`` and ``observed``. Akad sets
        ``clause_type`` to ``custom.<type>`` (a type that already starts with
        ``custom.<type>.`` is kept), fills ``clause_target`` with the check's
        name when it is None, and turns ``FAIL`` into ``WARN`` under
        ``on_fail: warn``. An exception becomes an ``ERROR`` clause."""

    def result(
        self,
        ok: bool,
        *,
        expected: Mapping[str, Any],
        observed: Mapping[str, Any],
        message: str = "",
        target: str | None = None,
    ) -> ClauseResult:
        """A PASS (*ok*) or FAIL clause of this check; *message* is kept for a failure only."""
        return ClauseResult(
            clause_type=self.clause_type,
            clause_target=target if target is not None else self.name,
            status=ClauseStatus.PASS if ok else ClauseStatus.FAIL,
            expected=dict(expected),
            observed=dict(observed),
            message="" if ok else message,
        )


# ── the registry ────────────────────────────────────────────────────────────

_CHECKS: dict[str, type[CustomCheck]] = {}        # register_check
_ENTRY_POINTS: dict[str, type[CustomCheck]] = {}  # entry points already loaded


def _key(name: str) -> str:
    key = name.strip() if isinstance(name, str) else ""
    if not _NAME.fullmatch(key):
        raise ValueError(
            f"Check type name {name!r} is not valid: use letters, digits, '_', '.' and '-', "
            "starting with a letter or '_'"
        )
    return key


def register_check(name: str, cls: type[CustomCheck]) -> None:
    """Register :class:`CustomCheck` subclass *cls* as check type *name*,
    the ``type`` a contract's ``custom_checks`` entry gives. Replaces an
    earlier registration of *name* and wins over an entry point of that name."""
    key = _key(name)
    if not (isinstance(cls, type) and issubclass(cls, CustomCheck)):
        raise TypeError(f"register_check({key!r}, ...): expected a subclass of akad.checks.CustomCheck, got {cls!r}")
    _check_params_model(key, cls)
    _CHECKS[key] = cls


def unregister_check(name: str) -> None:
    """Remove check type *name* (registered or loaded from an entry point; useful in tests)."""
    key = name.strip()
    _CHECKS.pop(key, None)
    _ENTRY_POINTS.pop(key, None)


def _entry_points(name: str | None = None) -> list[importlib.metadata.EntryPoint]:
    try:
        found = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # a broken distribution must not stop the run
        log.warning("Could not list the %r entry points", ENTRY_POINT_GROUP, exc_info=True)
        return []
    return [ep for ep in found if name is None or ep.name == name]


def registered_checks() -> tuple[str, ...]:
    """Every check type a contract can name: those registered with
    :func:`register_check` and those installed packages declare as
    ``akad.checks`` entry points (listed without being loaded)."""
    return tuple(sorted({*_CHECKS, *_ENTRY_POINTS, *(ep.name for ep in _entry_points())}))


def get_check(name: str) -> type[CustomCheck]:
    """The check class registered as *name*, loading its entry point the
    first time. Raises :class:`ValueError` naming the registered types if
    there is none, or saying why the entry point could not be used."""
    key = name.strip() if isinstance(name, str) else name
    if key in _CHECKS:
        return _CHECKS[key]
    if key in _ENTRY_POINTS:
        return _ENTRY_POINTS[key]
    points = _entry_points(key) if isinstance(key, str) and key else []
    if not points:
        known = registered_checks()
        listed = ", ".join(known) if known else "none"
        raise ValueError(
            f"unknown custom check type {name!r}; registered types: {listed}. Install the package that "
            f"provides it (an {ENTRY_POINT_GROUP!r} entry point) or call akad.register_check()"
        )
    point = points[0]
    try:
        cls = point.load()
    except Exception as exc:
        raise ValueError(
            f"custom check type {key!r}: entry point {point.value!r} could not be loaded "
            f"({type(exc).__name__}: {exc})"
        ) from exc
    if not (isinstance(cls, type) and issubclass(cls, CustomCheck)):
        raise ValueError(
            f"custom check type {key!r}: entry point {point.value!r} is not a subclass of akad.checks.CustomCheck"
        )
    _check_params_model(key, cls)
    _ENTRY_POINTS[key] = cls
    return cls


def _check_params_model(key: str, cls: type[CustomCheck]) -> None:
    params = getattr(cls, "Params", None)
    if not (isinstance(params, type) and issubclass(params, BaseModel)):
        raise ValueError(f"custom check type {key!r}: {cls.__name__}.Params must be a pydantic model (CheckParams)")
    reserved = RESERVED_KEYS & set(params.model_fields)
    if reserved:
        raise ValueError(
            f"custom check type {key!r}: {cls.__name__}.Params cannot have a field named "
            f"{', '.join(sorted(reserved))}; Akad reads these keys itself"
        )


# ── running a check ─────────────────────────────────────────────────────────

class MalformedResultError(Exception):
    """A custom check returned something that is not a well-formed clause result."""


def run_custom_check(spec: CustomCheckSpec, data: CheckData) -> list[ClauseResult]:
    """Run the check of contract entry *spec* on *data*. Never raises.

    - An exception (while creating the check or in :meth:`CustomCheck.run`)
      becomes one ``ERROR`` clause; its message is redacted when redaction
      is on (:func:`akad.secrets.redact_error_message`).
    - A result that is not a :class:`ClauseResult` or an iterable of them,
      an empty result, or a clause whose ``expected`` / ``observed`` is not a
      JSON object (or None), whose status is not a :class:`ClauseStatus`, or
      whose message or target is not text, becomes one ``ERROR`` clause.
    - Otherwise every clause gets ``clause_type`` ``custom.<type>`` and a
      target; ``ERROR`` and ``SKIPPED`` clauses get the ``observed``
      ``{"error": ...}`` / ``{"reason": ...}`` of the result format; and
      ``on_fail: warn`` turns ``FAIL`` into ``WARN``.
    """
    clause_type = f"{CLAUSE_TYPE_PREFIX}{spec.type}"
    target = spec.check_id
    try:
        check = spec.check()
        returned = check.run(data)
    except Exception as exc:
        return [_error_clause(clause_type, target, "custom check raised an exception",
                              f"custom check {target!r} raised {type(exc).__name__}: {exc}")]
    try:
        clauses = [_normalise(c, clause_type, target) for c in _as_list(returned)]
    except MalformedResultError as exc:
        return [_error_clause(clause_type, target, "custom check returned a malformed result",
                              f"custom check {target!r} returned a malformed result: {exc}")]
    return apply_on_fail(clauses, spec.on_fail)


def _error_clause(clause_type: str, target: str, error: str, message: str) -> ClauseResult:
    from akad.secrets import redact_error_message

    safe = redact_error_message(message)
    log.warning("%s", safe)
    return ClauseResult(
        clause_type=clause_type,
        clause_target=target,
        status=ClauseStatus.ERROR,
        expected={},
        observed={"error": error},
        message=safe,
    )


def _as_list(returned: Any) -> list[Any]:
    if isinstance(returned, ClauseResult):
        return [returned]
    if returned is None or isinstance(returned, str | bytes | Mapping):
        raise MalformedResultError(
            f"expected a ClauseResult or a list of them, got {type(returned).__name__}"
        )
    try:
        items = list(returned)
    except TypeError as exc:
        raise MalformedResultError(
            f"expected a ClauseResult or a list of them, got {type(returned).__name__}"
        ) from exc
    if not items:
        raise MalformedResultError("no clause result (return at least one)")
    return items


def _object(value: Any, what: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise MalformedResultError(f"{what} must be a dict (a JSON object), got {type(value).__name__}")
    return {str(k): v for k, v in value.items()}


def _normalise(item: Any, clause_type: str, target: str) -> ClauseResult:
    """*item* as a clause of the result format (see :func:`run_custom_check`)."""
    if not isinstance(item, ClauseResult):
        raise MalformedResultError(f"expected a ClauseResult, got {type(item).__name__}")
    try:
        status = ClauseStatus(item.status)
    except ValueError as exc:
        raise MalformedResultError(f"status {item.status!r} is not a ClauseStatus") from exc
    message = "" if item.message is None else item.message
    if not isinstance(message, str):
        raise MalformedResultError(f"message must be text, got {type(message).__name__}")
    if item.clause_target is not None and not isinstance(item.clause_target, str):
        raise MalformedResultError(f"clause_target must be text or None, got {type(item.clause_target).__name__}")
    keys = item.violating_keys
    if keys is not None and not (isinstance(keys, list) and all(isinstance(k, Mapping) for k in keys)):
        raise MalformedResultError("violating_keys must be a list of dicts or None")
    expected = _object(item.expected, "expected")
    observed = _object(item.observed, "observed")
    if status == ClauseStatus.ERROR and not isinstance(observed.get("error"), str):
        observed = {**observed, "error": message or "custom check reported an error"}
    if status == ClauseStatus.SKIPPED and not isinstance(observed.get("reason"), str):
        observed = {**observed, "reason": message or "custom check skipped"}
    own = item.clause_type if isinstance(item.clause_type, str) else ""
    return ClauseResult(
        clause_type=own if own.startswith(f"{clause_type}.") else clause_type,
        clause_target=item.clause_target if item.clause_target is not None else target,
        status=status,
        expected=expected,
        observed=observed,
        message=message,
        rule_id=item.rule_id if isinstance(item.rule_id, str) else None,
        violating_keys=None if keys is None else [dict(k) for k in keys],
    )


__all__ = [
    "CLAUSE_TYPE_PREFIX", "ENTRY_POINT_GROUP", "RESERVED_KEYS", "CheckData", "CheckParams", "CustomCheck",
    "get_check", "register_check", "registered_checks", "run_custom_check", "unregister_check",
]
