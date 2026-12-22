"""Compare two contract versions and classify each change as breaking or
non-breaking for a consumer relying on the OLD contract's guarantees.

`akad diff` (see akad.cli) wraps this module for command-line use.

The rule applied throughout: loosening a producer guarantee is breaking
(a consumer that relied on the old, stricter guarantee may now fail);
tightening one is non-breaking (anything that satisfied the new, stricter
guarantee also satisfied the old, looser one). Raising a maximum, lowering a
minimum, removing a check, moving a gate or a check's ``on_fail`` from
``fail`` to ``warn``, and letting a check tolerate more violating rows
(``max_violations``, ``max_violation_percentage``) are all loosening, so all
are BREAKING. A column's ``classification`` is a handling guarantee:
lowering it (``pii`` to ``public``) or removing it is BREAKING, raising or
adding it NON_BREAKING. In ``distribution``, widening a statistic's bounds,
raising ``max_psi`` or removing a check or quantile is BREAKING, and any
change to a PSI reference (bins, proportions or the file named) is BREAKING
too. Any change to the definition of an aggregate,
reconciliation, temporal or transition rule, or to the periods, is
conservatively breaking, because strictness cannot be judged statically.
The same holds for ``custom_checks``: adding one is NON_BREAKING; removing
one, or changing its type or parameters, is BREAKING.

How it stays complete: the differ walks the pydantic ``DataContract`` model
field by field, so every field is compared, and classifies each change with
``_POLICY``, a table keyed by field path (``*`` stands for one item of a
list or mapping: a column name, a rule name, a dataset alias). A field with
no entry in the table is still reported, as BREAKING, and the unit test
``test_every_contract_field_has_a_diff_policy`` fails until it is given one.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum, StrEnum
from typing import Any, get_args

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from akad.models.contract import DataContract


class DiffSeverity(StrEnum):
    BREAKING     = "BREAKING"
    NON_BREAKING = "NON_BREAKING"


@dataclass
class DiffEntry:
    severity: DiffSeverity
    path:     str
    message:  str


_BREAKING     = DiffSeverity.BREAKING
_NON_BREAKING = DiffSeverity.NON_BREAKING


@dataclass(frozen=True)
class _Context:
    """The two whole contracts, for policies that read a sibling field."""

    old: DataContract
    new: DataContract


# ─── Leaf policies: classify one changed value ───────────────────────────────
#
# A leaf receives the old and new values as plain JSON-like data (enums as
# their value, dates as ISO text, models as dicts). None means "not set".


class _Leaf:
    def classify(self, path: str, old: Any, new: Any, ctx: _Context) -> DiffEntry:
        raise NotImplementedError


@dataclass(frozen=True)
class _Fixed(_Leaf):
    """Every change has the same severity.

    *template* formats the message from ``{old}`` and ``{new}``. With
    *show_values* False the values are left out of the message, for fields
    that may hold credentials (connection strings, catalog properties).
    """

    severity:    DiffSeverity
    template:    str | None = None
    show_values: bool = True

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        if self.template is not None:
            message = self.template.format(old=old, new=new)
        elif not self.show_values:
            message = "changed (values not shown)"
        elif old is None:
            message = f"set to {new!r}"
        elif new is None:
            message = f"removed (was {old!r})"
        else:
            message = f"changed from {old!r} to {new!r}"
        return DiffEntry(self.severity, path, message)


@dataclass(frozen=True)
class _Bound(_Leaf):
    """An optional numeric bound; None means no constraint.

    *higher_is_looser* is True for an upper-bound-style field (max_rows,
    max_value, max_age_hours: a bigger number permits more), and False for
    a lower-bound-style field (min_rows, min_value: a bigger number
    permits less).
    """

    higher_is_looser: bool

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        if old is None:
            bound = f"<= {new}" if self.higher_is_looser else f">= {new}"
            return DiffEntry(_NON_BREAKING, path, f"added constraint ({bound})")
        if new is None:
            return DiffEntry(_BREAKING, path, f"removed constraint (was {old})")
        loosened = (new > old) if self.higher_is_looser else (new < old)
        return DiffEntry(_BREAKING if loosened else _NON_BREAKING, path, f"changed from {old} to {new}")


@dataclass(frozen=True)
class _Flag(_Leaf):
    """A boolean switch. *true_is_stricter* says which way tightens; None
    (an absent section) counts as *default*."""

    true_is_stricter: bool
    default:          bool
    loosened:         str | None = None
    tightened:        str | None = None

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        old = self.default if old is None else old
        new = self.default if new is None else new
        loosened = bool(old) == self.true_is_stricter
        custom = self.loosened if loosened else self.tightened
        return DiffEntry(
            _BREAKING if loosened else _NON_BREAKING, path, custom or f"changed from {old} to {new}",
        )


@dataclass(frozen=True)
class _Requirement(_Leaf):
    """An optional requirement such as ``timezone_aware``: setting it
    tightens, removing it or flipping it to the other value loosens."""

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        if old is None:
            return DiffEntry(_NON_BREAKING, path, f"added constraint ({new})")
        if new is None:
            return DiffEntry(_BREAKING, path, f"removed constraint (was {old})")
        return DiffEntry(_BREAKING, path, f"changed from {old} to {new}")


def _gate_loosened(old: Any, new: Any) -> bool:
    return bool(old == "fail" and new == "warn")


@dataclass(frozen=True)
class _OnBreach(_Leaf):
    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        severity = _BREAKING if _gate_loosened(old, new) else _NON_BREAKING
        return DiffEntry(severity, path, f"changed from {old!r} to {new!r}")


@dataclass(frozen=True)
class _OnError(_Leaf):
    """``on_error`` unset falls back to ``on_breach``, so judge the value in effect."""

    def classify(self, path: str, old: Any, new: Any, ctx: _Context) -> DiffEntry:
        effective_old = old if old is not None else ctx.old.on_breach
        effective_new = new if new is not None else ctx.new.on_breach
        message = f"changed from {old!r} to {new!r}"
        if old is None or new is None:
            message += f" (in effect: {effective_old!r} -> {effective_new!r})"
        severity = _BREAKING if _gate_loosened(effective_old, effective_new) else _NON_BREAKING
        return DiffEntry(severity, path, message)


@dataclass(frozen=True)
class _OnFail(_Leaf):
    """A check's ``on_fail``: ``fail`` to ``warn`` loosens (a failure of the
    check no longer makes a breach). Unset means ``fail``, except on a column,
    which then follows ``schema.on_fail`` (*inherits_schema*)."""

    inherits_schema: bool = False

    def _effective(self, value: Any, contract: DataContract) -> str:
        if value is not None:
            return str(value)
        if self.inherits_schema and contract.schema_ is not None:
            return contract.schema_.on_fail
        return "fail"

    def classify(self, path: str, old: Any, new: Any, ctx: _Context) -> DiffEntry:
        effective_old, effective_new = self._effective(old, ctx.old), self._effective(new, ctx.new)
        message = f"changed from {old!r} to {new!r}"
        if old is None or new is None:
            message += f" (in effect: {effective_old!r} -> {effective_new!r})"
        if _gate_loosened(effective_old, effective_new):
            return DiffEntry(_BREAKING, path, f"{message}: a failure no longer breaches the contract")
        return DiffEntry(_NON_BREAKING, path, message)


@dataclass(frozen=True)
class _Reaction(_Leaf):
    """``periods.on_missing`` and ``on_schema_drift``: a milder reaction
    loosens. Unset ranks below ``fail`` where it only fails in part."""

    ranks: Mapping[str | None, int]

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        severity = _BREAKING if self.ranks[new] < self.ranks[old] else _NON_BREAKING
        return DiffEntry(severity, path, f"changed from {old or 'the default'!r} to {new or 'the default'!r}")


@dataclass(frozen=True)
class _ViolationLimit(_Leaf):
    """``max_violations`` / ``max_violation_percentage``. Unset means no
    violating row is tolerated, so setting a limit above 0 or raising it
    loosens, and removing it or lowering it tightens."""

    unit: str

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        if old is None:
            severity = _BREAKING if new > 0 else _NON_BREAKING
            return DiffEntry(severity, path, f"now tolerates up to {new}{self.unit}")
        if new is None:
            return DiffEntry(_NON_BREAKING, path, f"limit removed (was {old}{self.unit}): no violation is tolerated")
        loosened = new > old
        return DiffEntry(_BREAKING if loosened else _NON_BREAKING, path, f"changed from {old} to {new}{self.unit}")


_ROW_LIMIT     = _ViolationLimit(" violating row(s)")
_PERCENT_LIMIT = _ViolationLimit("% violating rows")
_LIMITS: dict[str, _Leaf] = {"max_violations": _ROW_LIMIT, "max_violation_percentage": _PERCENT_LIMIT}


@dataclass(frozen=True)
class _AllowedValues(_Leaf):
    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        old_set, new_set = set(old or []), set(new or [])
        added   = sorted(new_set - old_set, key=str)
        removed = sorted(old_set - new_set, key=str)
        if old is None:
            return DiffEntry(_NON_BREAKING, path, f"added constraint: {sorted(new_set, key=str)}")
        if new is None:
            return DiffEntry(_BREAKING, path, "removed constraint (no longer limited to a fixed set)")
        if added:
            return DiffEntry(_BREAKING, path, f"now allows additional values: {added}")
        return DiffEntry(_NON_BREAKING, path, f"no longer allows: {removed}")


# What each `compatibility` value promises; a change keeps every promise or breaks.
_GUARANTEES: dict[str, frozenset[str]] = {
    "none":     frozenset(),
    "backward": frozenset({"backward"}),
    "forward":  frozenset({"forward"}),
    "full":     frozenset({"backward", "forward"}),
}


@dataclass(frozen=True)
class _Compatibility(_Leaf):
    """``compatibility``: a value that keeps every promise of the old one
    (``none`` -> anything, anything -> ``full``) is non-breaking; dropping a
    promise (``full`` -> ``backward``, ``backward`` -> ``forward``, anything
    -> ``none``) is breaking. The old contract's value governs the diff that
    changes it, so a new value takes effect from the next version."""

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        old, new = old or "none", new or "none"
        if _GUARANTEES[old] <= _GUARANTEES[new]:
            return DiffEntry(
                _NON_BREAKING, path,
                f"tightened from {old!r} to {new!r}; enforced from the next version on "
                f"(this change is checked against {old!r})",
            )
        return DiffEntry(
            _BREAKING, path,
            f"loosened from {old!r} to {new!r}; consumers relied on the {old!r} promise "
            f"(this change is still checked against {old!r})",
        )


_CLASSIFICATION_RANK = {None: 0, "public": 1, "confidential": 2, "pii": 3}


@dataclass(frozen=True)
class _Classification(_Leaf):
    """A column's ``classification``: a promise to consumers about how its
    values must be handled. Unset < ``public`` < ``confidential`` < ``pii``:
    a stricter level tightens the promise; a looser one, or removing it,
    loosens it (a consumer may now treat sensitive values as shareable)."""

    def classify(self, path: str, old: Any, new: Any, _ctx: _Context) -> DiffEntry:
        loosened = _CLASSIFICATION_RANK[new] < _CLASSIFICATION_RANK[old]
        if new is None:
            message = f"classification removed (was {old!r})"
        elif old is None:
            message = f"classified {new!r}"
        else:
            message = f"classification changed from {old!r} to {new!r}"
        if loosened:
            message += ": values are handled less strictly"
        return DiffEntry(_BREAKING if loosened else _NON_BREAKING, path, message)


# ─── Container policies: where the walk goes deeper ──────────────────────────

_Summary = Callable[[str, Any, Any, list[DiffEntry]], list[DiffEntry]]


@dataclass(frozen=True)
class _Section:
    """A nested (usually optional) model whose fields are compared one by one.

    With *summary*, the changes inside are folded into entries at the
    section's own path instead (see ``_periods_summary``).
    """

    summary: _Summary | None = None


@dataclass(frozen=True)
class _Keyed:
    """A list or mapping of models, matched by a stable identity.

    *identity* names the field that identifies a list item (column name,
    rule name); a mapping is matched by its keys. Items whose identity
    repeats (two quality rules on one column) are told apart by position:
    ``quality.amount[2]``. An item on one side only is reported once, as
    *added* or *removed*; a matched item has its fields compared under
    ``<path>.*``. With *summary*, a matched item's changes are folded into
    entries at the item's path (one entry per rule).
    """

    noun:     str
    identity: str | None = None
    added:    DiffSeverity = _NON_BREAKING
    removed:  DiffSeverity = _BREAKING
    summary:  _Summary | None = None


_Policy = _Leaf | _Section | _Keyed


# ─── Summaries: one entry per rule, as `akad diff` has always printed ────────

def _changed_fields(path: str, entries: list[DiffEntry]) -> dict[str, DiffEntry]:
    """The first-level field under *path* that each entry is about."""
    out: dict[str, DiffEntry] = {}
    for entry in entries:
        field = entry.path[len(path) + 1:].split(".")[0]
        if field not in out or entry.severity == _BREAKING:
            out[field] = entry
    return out


_DOC_FIELDS = frozenset({"source", "description"})


def _rule_summary(path: str, _old: Any, _new: Any, entries: list[DiffEntry]) -> list[DiffEntry]:
    fields = _changed_fields(path, entries)
    if not fields:
        return []
    breaking = sorted(f for f, e in fields.items() if e.severity == _BREAKING)
    if breaking:
        return [DiffEntry(_BREAKING, path, f"definition changed: {', '.join(breaking)}")]
    if set(fields) <= _DOC_FIELDS:
        return [DiffEntry(_NON_BREAKING, path, "source or description changed")]
    return [DiffEntry(_NON_BREAKING, path, f"changed: {', '.join(sorted(fields))}")]


def _business_rule_summary(path: str, old: Any, new: Any, entries: list[DiffEntry]) -> list[DiffEntry]:
    fields = _changed_fields(path, entries)
    # An expression's strictness can't be inferred statically, so any change
    # to an existing rule's logic is conservatively flagged as breaking:
    # better a false alarm a human dismisses than a silent gap in coverage.
    if "expression" in fields:
        return [DiffEntry(
            _BREAKING, path, f"expression changed from {old.expression!r} to {new.expression!r}",
        )]
    breaking = sorted(f for f, e in fields.items() if e.severity == _BREAKING)
    if breaking:
        return [DiffEntry(_BREAKING, path, f"enforcement changed: {', '.join(breaking)}")]
    out: list[DiffEntry] = []
    for field in sorted(fields):
        if field == "key":
            # The key only names the reported rows: which rows pass is unchanged.
            out.append(DiffEntry(_NON_BREAKING, path, f"key changed from {old.key} to {new.key}"))
        elif field in _CHECK_LEVEL_FIELDS:
            out.append(DiffEntry(_NON_BREAKING, path, f"{field} {fields[field].message}"))
        else:
            out.append(DiffEntry(_NON_BREAKING, path, f"{field} changed"))
    return out


_CHECK_LEVEL_FIELDS = frozenset({"on_fail", "max_violations", "max_violation_percentage"})


def _custom_check_summary(path: str, old: Any, new: Any, entries: list[DiffEntry]) -> list[DiffEntry]:
    """A matched ``custom_checks`` entry: its parameters are not model fields
    (the check's own Params model defines them), so they are compared here.
    Whether new parameters are stricter cannot be judged, so any change is
    breaking. Values are not shown: a parameter may hold anything."""
    old_params, new_params = _plain(old.params), _plain(new.params)
    if old_params == new_params:
        return entries
    changed = sorted(k for k in {*old_params, *new_params} if old_params.get(k) != new_params.get(k))
    return [*entries, DiffEntry(_BREAKING, path, f"parameters changed: {', '.join(changed)}")]


def _periods_summary(path: str, old: Any, new: Any, entries: list[DiffEntry]) -> list[DiffEntry]:
    if old is None:
        return [DiffEntry(_NON_BREAKING, path, "period definition added")]
    if new is None:
        return [DiffEntry(_BREAKING, path, "period definition removed")]
    own = [e for e in entries if e.path == f"{path}.on_missing"]
    entries = [e for e in entries if e not in own]
    if not entries:
        return own
    severity = _BREAKING if any(e.severity == _BREAKING for e in entries) else _NON_BREAKING
    return [DiffEntry(severity, path, "period definition changed"), *own]


def _psi_summary(path: str, old: Any, new: Any, entries: list[DiffEntry]) -> list[DiffEntry]:
    if old is None:
        return [DiffEntry(_NON_BREAKING, path, "PSI check added")]
    if new is None:
        return [DiffEntry(_BREAKING, path, "PSI check removed")]
    return entries


# ─── The classification table ────────────────────────────────────────────────
#
# Every field of DataContract, at every depth, has an entry: a leaf policy
# (the value is compared whole), _Section (compare the nested model's fields)
# or _Keyed (match the items, then compare their fields under `.*`).

_INFO     = _Fixed(_NON_BREAKING)   # documentation and ownership: no effect on the data
_ALWAYS   = _Fixed(_BREAKING)       # any change alters what is read or checked
_IDENTITY = _Fixed(_NON_BREAKING)   # the matching key of a _Keyed item: equal by construction

# Where the data is read from. A connection string or catalog properties may
# hold credentials, so their values never appear in the output.
_DATASET_FIELDS: dict[str, _Policy] = {
    "format":             _ALWAYS,
    "location":           _ALWAYS,
    "table_name":         _ALWAYS,
    "connection_string":  _Fixed(_BREAKING, show_values=False),
    "partition_column":   _ALWAYS,
    "catalog_name":       _ALWAYS,
    "catalog_properties": _Fixed(_BREAKING, show_values=False),
    "where":              _ALWAYS,
    "on_schema_drift":    _Reaction({"ignore": 0, "warn": 1, None: 2, "fail": 2}),
}

# Fields every rule type has (RuleMeta). Only the documentation is non-breaking.
_RULE_META_FIELDS: dict[str, _Policy] = {
    "name":            _IDENTITY,
    "description":     _INFO,
    "source":          _INFO,
    "severity":        _ALWAYS,
    "override_column": _ALWAYS,
    "effective_from":  _ALWAYS,
    "effective_to":    _ALWAYS,
    "tolerance":       _ALWAYS,
    "on_fail":         _OnFail(),
}

# The definition of each rule type. Whether a changed expression, measure,
# key or threshold is looser or stricter can't be judged statically, so
# every change is breaking. Nested specs (measures, sides, lookups, ...) are
# compared whole.
_RULE_SECTIONS: dict[str, tuple[str, ...]] = {
    "row_rules":            ("dataset", "where", "expect", "key"),
    "aggregate_rules":      ("dataset", "group_by", "measures", "expect", "unique"),
    "reconciliation_rules": ("kind", "left", "right", "sides", "by", "on", "match_where", "lookups",
                             "expect", "missing"),
    "temporal_rules":       ("kind", "dataset", "key", "when_previous", "current", "previous", "expect",
                             "cond", "max"),
    "transition_rules":     ("dataset", "state", "from", "to", "when", "when_exists", "forbid", "requires",
                             "requires_run", "allowed_transitions"),
}


# Statistics of a distribution check with min/max bounds (quantiles too, per key).
_DISTRIBUTION_STATS = ("mean", "stddev", "distinct_count", "distinct_ratio", "sum")
_STAT_BOUNDS: dict[str, _Policy] = {"min": _Bound(higher_is_looser=False), "max": _Bound(higher_is_looser=True)}


def _prefixed(prefix: str, fields: Mapping[str, _Policy]) -> dict[str, _Policy]:
    return {f"{prefix}.{name}": policy for name, policy in fields.items()}


_POLICY: dict[str, _Policy] = {
    "apiVersion": _ALWAYS,
    "kind":       _ALWAYS,

    "metadata":             _Section(),
    "metadata.name":        _INFO,
    "metadata.version":     _INFO,
    "metadata.description": _INFO,
    "metadata.owner":       _Section(),
    "metadata.owner.team":  _INFO,
    "metadata.owner.email": _INFO,
    "metadata.tags":        _INFO,

    "dataset": _Section(),
    **_prefixed("dataset", _DATASET_FIELDS),

    "on_breach": _OnBreach(),
    "on_error":  _OnError(),

    "compatibility": _Compatibility(),

    "consumers":         _Keyed("consumer", identity="team", removed=_NON_BREAKING),
    "consumers.*.team":  _IDENTITY,
    "consumers.*.email": _INFO,

    "schema":                          _Section(),
    "schema.enforce_no_extra_columns": _Flag(true_is_stricter=True, default=False),
    "schema.on_fail":                  _OnFail(),
    "schema.columns":                  _Keyed("column", identity="name"),
    "schema.columns.*.name":           _IDENTITY,
    "schema.columns.*.type":           _Fixed(_BREAKING, template="type changed from {old} to {new}"),
    "schema.columns.*.nullable":       _Flag(
        true_is_stricter=False, default=True,
        loosened="became nullable (was guaranteed non-null)",
        tightened="became non-nullable (was nullable)",
    ),
    "schema.columns.*.description":    _INFO,
    "schema.columns.*.allowed_values": _AllowedValues(),
    "schema.columns.*.timezone_aware": _Requirement(),
    "schema.columns.*.on_fail":        _OnFail(inherits_schema=True),
    "schema.columns.*.classification": _Classification(),
    **_prefixed("schema.columns.*", _LIMITS),

    "freshness":                         _Section(),
    "freshness.max_age_hours":           _Bound(higher_is_looser=True),
    "freshness.check_column":            _ALWAYS,   # a different column is checked
    "freshness.timezone":                _ALWAYS,   # naive values move by hours, either way
    "freshness.max_future_skew_minutes": _Bound(higher_is_looser=True),
    # `unit` decides which instant each check_column value means.
    "freshness.unit":                    _Fixed(_BREAKING, template="epoch unit changed from {old} to {new}"),
    "freshness.on_fail":                 _OnFail(),

    "volume":                      _Section(),
    "volume.min_rows":             _Bound(higher_is_looser=False),
    "volume.max_rows":             _Bound(higher_is_looser=True),
    "volume.scope":                _ALWAYS,   # a different set of rows is counted
    "volume.max_drop_percentage":  _Bound(higher_is_looser=True),
    "volume.max_spike_percentage": _Bound(higher_is_looser=True),
    "volume.on_fail":              _OnFail(),

    "quality":                            _Keyed("quality rule", identity="column"),
    "quality.*.column":                   _IDENTITY,
    "quality.*.max_null_percentage":      _Bound(higher_is_looser=True),
    "quality.*.max_duplicate_percentage": _Bound(higher_is_looser=True),
    "quality.*.min_value":                _Bound(higher_is_looser=False),
    "quality.*.max_value":                _Bound(higher_is_looser=True),
    # Whether one regular expression accepts more than another can't be
    # judged statically: adding a pattern tightens, any other change is breaking.
    "quality.*.pattern":                  _Requirement(),
    "quality.*.min_length":               _Bound(higher_is_looser=False),
    "quality.*.max_length":               _Bound(higher_is_looser=True),
    "quality.*.unique":                   _Flag(
        true_is_stricter=True, default=False,
        loosened="no longer required to be unique", tightened="now required to be unique",
    ),
    "quality.*.precision":                _Bound(higher_is_looser=True),
    # With precision set, a different scale trades digits before the point
    # for digits after it, so every change of an existing scale is breaking.
    "quality.*.scale":                    _Requirement(),
    "quality.*.on_fail":                  _OnFail(),
    **_prefixed("quality.*", _LIMITS),

    "distribution":                  _Keyed("distribution check", identity="column"),
    "distribution.*.column":         _IDENTITY,
    "distribution.*.on_fail":        _OnFail(),
    **{f"distribution.*.{stat}": _Section() for stat in _DISTRIBUTION_STATS},
    **{f"distribution.*.{stat}.{bound}": policy for stat in _DISTRIBUTION_STATS
       for bound, policy in _STAT_BOUNDS.items()},
    # Adding a quantile adds a check; removing one (or renaming p95 to p90) removes one.
    "distribution.*.quantiles":      _Keyed("quantile"),
    **_prefixed("distribution.*.quantiles.*", _STAT_BOUNDS),
    "distribution.*.psi":            _Section(summary=_psi_summary),
    "distribution.*.psi.max_psi":    _Bound(higher_is_looser=True),
    # Whether new reference bins are stricter cannot be judged: any change breaks.
    **dict.fromkeys(
        (f"distribution.*.psi.{f}" for f in ("edges", "categories", "proportions", "reference")),
        _Fixed(_BREAKING, template="reference distribution changed"),
    ),

    "business_rules": _Keyed("business rule", identity="name", summary=_business_rule_summary),
    **_prefixed("business_rules.*", _RULE_META_FIELDS),
    "business_rules.*.expression": _ALWAYS,
    "business_rules.*.key":        _INFO,   # names the reported rows; which rows pass is unchanged
    **_prefixed("business_rules.*", _LIMITS),

    "datasets": _Keyed("dataset"),
    **_prefixed("datasets.*", _DATASET_FIELDS),

    "periods":        _Section(summary=_periods_summary),
    "periods.column": _ALWAYS,
    "periods.grain":  _ALWAYS,
    "periods.on_missing": _Reaction({"ignore": 0, "warn": 1, None: 2, "fail": 3}),
    "periods.keys":   _ALWAYS,

    **{section: _Keyed("rule", identity="name", summary=_rule_summary) for section in _RULE_SECTIONS},
    **{
        f"{section}.*.{field}": policy
        for section, own in _RULE_SECTIONS.items()
        for field, policy in {**_RULE_META_FIELDS, **dict.fromkeys(own, _ALWAYS)}.items()
    },
    **_prefixed("row_rules.*", _LIMITS),

    # Identified by name, else by type; parameters are compared by the summary.
    "custom_checks":           _Keyed("custom check", identity="check_id", summary=_custom_check_summary),
    "custom_checks.*.type":    _Fixed(_BREAKING, template="check type changed from {old} to {new}"),
    "custom_checks.*.name":    _INFO,
    "custom_checks.*.on_fail": _OnFail(),
}


# ─── The walk ────────────────────────────────────────────────────────────────

def _plain(value: Any) -> Any:
    """*value* as JSON-like data, so equal contracts compare equal."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def _model_class(annotation: Any) -> type[BaseModel] | None:
    """The pydantic model inside a field type such as ``list[X]`` or ``X | None``."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in get_args(annotation):
        found = _model_class(arg)
        if found is not None:
            return found
    return None


def _is_default(info: FieldInfo, value: Any) -> bool:
    return not info.is_required() and _plain(value) == _plain(info.get_default(call_default_factory=True))


@dataclass(frozen=True)
class _Walk:
    ctx: _Context
    out: list[DiffEntry]
    #: "both" when the enclosing section exists in both contracts; "added" or
    #: "removed" when it exists in only one, so only its set fields are reported.
    mode: str = "both"

    def into(self, out: list[DiffEntry], mode: str | None = None) -> _Walk:
        return _Walk(self.ctx, out, mode or self.mode)

    def model(self, cls: type[BaseModel], old: Any, new: Any, path: str, pattern: str) -> None:
        for name, info in cls.model_fields.items():
            key = info.alias or name
            o = getattr(old, name) if old is not None else None
            n = getattr(new, name) if new is not None else None
            if self.mode != "both" and _is_default(info, n if self.mode == "added" else o):
                continue
            self.field(
                info, o, n, f"{path}.{key}" if path else key, f"{pattern}.{key}" if pattern else key,
            )

    def field(self, info: FieldInfo, old: Any, new: Any, path: str, pattern: str) -> None:
        policy = _POLICY.get(pattern)
        if isinstance(policy, _Section):
            self.section(policy, _required_model(info, pattern), old, new, path, pattern)
        elif isinstance(policy, _Keyed):
            self.keyed(policy, _required_model(info, pattern), old, new, path, pattern)
        elif _plain(old) != _plain(new):
            if policy is None:
                entry = DiffEntry(
                    _BREAKING, path,
                    "changed; this field has no diff classification, so the change is treated as breaking",
                )
            else:
                entry = policy.classify(path, _plain(old), _plain(new), self.ctx)
            if self.mode == "added":
                # A whole new section adds checks: nothing in it loosens one.
                entry = replace(entry, severity=_NON_BREAKING)
            self.out.append(entry)

    def section(
        self, policy: _Section, cls: type[BaseModel], old: Any, new: Any, path: str, pattern: str,
    ) -> None:
        if old is None and new is None:
            return
        if policy.summary is not None:
            inner: list[DiffEntry] = []
            if old is not None and new is not None:
                self.into(inner).model(cls, old, new, path, pattern)
            self.out.extend(policy.summary(path, old, new, inner))
            return
        mode = self.mode if old is not None and new is not None else ("added" if old is None else "removed")
        self.into(self.out, mode).model(cls, old, new, path, pattern)

    def keyed(
        self, policy: _Keyed, cls: type[BaseModel], old: Any, new: Any, path: str, pattern: str,
    ) -> None:
        pairs, removed, added = _match(old, new, policy.identity)
        for label, _item in sorted(removed, key=lambda r: r[0]):
            self.out.append(DiffEntry(policy.removed, f"{path}.{label}", f"{policy.noun} removed"))
        for label, _item in sorted(added, key=lambda a: a[0]):
            self.out.append(DiffEntry(policy.added, f"{path}.{label}", f"{policy.noun} added"))
        for label, o, n in sorted(pairs, key=lambda p: p[0]):
            item_path = f"{path}.{label}"
            inner: list[DiffEntry] = []
            self.into(inner, "both").model(cls, o, n, item_path, f"{pattern}.*")
            self.out.extend(policy.summary(item_path, o, n, inner) if policy.summary else inner)


def _required_model(info: FieldInfo, pattern: str) -> type[BaseModel]:
    cls = _model_class(info.annotation)
    if cls is None:
        raise TypeError(f"diff policy for {pattern!r} expects a nested model")
    return cls


def _groups(items: Any, identity: str | None) -> dict[str, list[Any]]:
    """Items grouped by identity, in contract order."""
    if not items:
        return {}
    if isinstance(items, Mapping):
        return {str(k): [v] for k, v in items.items()}
    groups: dict[str, list[Any]] = {}
    for item in items:
        groups.setdefault(str(getattr(item, identity)) if identity else "", []).append(item)
    return groups


def _label(key: str, index: int, count: int) -> str:
    if not key:
        return str(index + 1)   # a list without identity: positional
    return key if count == 1 else f"{key}[{index + 1}]"


def _match(
    old: Any, new: Any, identity: str | None,
) -> tuple[list[tuple[str, Any, Any]], list[tuple[str, Any]], list[tuple[str, Any]]]:
    """Pair the items of two lists or mappings by identity.

    Within one identity, identical items are paired first (so reordering or
    removing one of two rules on a column is read correctly), then the rest
    by position. Returns (label, old, new) pairs, removed and added items.
    """
    old_groups, new_groups = _groups(old, identity), _groups(new, identity)
    pairs: list[tuple[str, Any, Any]] = []
    removed: list[tuple[str, Any]] = []
    added: list[tuple[str, Any]] = []
    for key in [*old_groups, *(k for k in new_groups if k not in old_groups)]:
        olds, news = old_groups.get(key, []), new_groups.get(key, [])
        old_left, new_left = list(range(len(olds))), list(range(len(news)))
        for i in range(len(olds)):
            same = next((j for j in new_left if _plain(news[j]) == _plain(olds[i])), None)
            if same is not None:
                old_left.remove(i)
                new_left.remove(same)
        for i, j in zip(old_left, new_left, strict=False):
            pairs.append((_label(key, i, len(olds)), olds[i], news[j]))
        removed += [(_label(key, i, len(olds)), olds[i]) for i in old_left[len(new_left):]]
        added += [(_label(key, j, len(news)), news[j]) for j in new_left[len(old_left):]]
    return pairs, removed, added


# ─── The compatibility policy ────────────────────────────────────────────────
#
# `compatibility` (backward | forward | full | none) judges the schema section
# only, as a schema registry does. A contract's schema "reads" data when that
# data passes its schema checks. Data written under contract W always passes
# reader contract R's checks only if, for R and W:
#
# - every column R declares is declared in W (Akad requires each declared
#   column to be present: a column W does not declare may be missing);
# - W's type accepts no value class R's type refuses (integer = long;
#   date accepts timestamps; timestamp with timezone_aware unset accepts
#   zoned and naive ones);
# - a column R declares non-nullable is non-nullable in W;
# - a column R limits to allowed_values is limited in W to a subset of them;
# - if R sets enforce_no_extra_columns, W sets it too and declares no column
#   R lacks (W's data may carry any column W does not forbid).
#
# backward: R = new, W = old (the new contract reads old data; upgrade the
# consumers first). forward: R = old, W = new (old consumers read new data;
# upgrade the producer first). full: both.

_VALUE_CLASSES: dict[str, frozenset[str]] = {
    "integer": frozenset({"integer"}),
    "long":    frozenset({"integer"}),
    "date":    frozenset({"date", "timestamp_naive", "timestamp_zoned"}),
}


def _value_classes(col: Any) -> frozenset[str]:
    """The classes of values the ``schema.column_type`` check accepts for *col*."""
    type_ = col.type.value
    if type_ == "timestamp":
        if col.timezone_aware is None:
            return frozenset({"timestamp_naive", "timestamp_zoned"})
        return frozenset({"timestamp_zoned" if col.timezone_aware else "timestamp_naive"})
    return _VALUE_CLASSES.get(type_, frozenset({type_}))


def _type_label(col: Any) -> str:
    if col.type.value == "timestamp" and col.timezone_aware is not None:
        return f"timestamp, timezone_aware: {str(col.timezone_aware).lower()}"
    return str(col.type.value)


def _columns_by_name(schema: Any) -> dict[str, Any]:
    """The first column of each name, in contract order."""
    out: dict[str, Any] = {}
    for col in schema.columns if schema is not None else []:
        out.setdefault(col.name, col)
    return out


def _reads(
    reader: DataContract, writer: DataContract, reader_name: str, writer_name: str,
) -> list[tuple[str, str]]:
    """(path, reason) for each way data written under *writer* can fail the
    schema checks of *reader*."""
    r_schema, w_schema = reader.schema_, writer.schema_
    r_cols = _columns_by_name(r_schema)
    w_cols = _columns_by_name(w_schema)
    out: list[tuple[str, str]] = []
    for name, r in r_cols.items():
        path = f"schema.columns.{name}"
        w = w_cols.get(name)
        if w is None:
            out.append((path, f"the {reader_name} contract requires this column, and data written under "
                              f"the {writer_name} contract may not have it"))
            continue
        if not _value_classes(w) <= _value_classes(r):
            field = "type" if w.type != r.type else "timezone_aware"
            out.append((f"{path}.{field}", f"the {reader_name} contract's type ({_type_label(r)}) refuses values "
                                           f"the {writer_name} contract's type ({_type_label(w)}) allows"))
        if not r.nullable and w.nullable:
            out.append((f"{path}.nullable", f"the {reader_name} contract declares it non-nullable, and data "
                                            f"written under the {writer_name} contract may hold NULLs"))
        if r.allowed_values is not None and (
            w.allowed_values is None or not set(w.allowed_values) <= set(r.allowed_values)
        ):
            out.append((f"{path}.allowed_values", f"the {reader_name} contract allows fewer values than the "
                                                  f"{writer_name} contract"))
    if r_schema is not None and r_schema.enforce_no_extra_columns:
        if not (w_schema is not None and w_schema.enforce_no_extra_columns):
            out.append(("schema.enforce_no_extra_columns",
                        f"the {reader_name} contract refuses undeclared columns, and data written under the "
                        f"{writer_name} contract may carry them"))
        out.extend(
            (f"schema.columns.{name}", f"the {reader_name} contract refuses undeclared columns, and data "
                                       f"written under the {writer_name} contract may carry this one")
            for name in w_cols if name not in r_cols
        )
    return out


def compatibility_violations(old: DataContract, new: DataContract) -> list[DiffEntry]:
    """The schema changes from *old* to *new* that break the ``compatibility``
    policy of *old* (the policy in force when the change is made), as
    BREAKING entries. Empty under ``compatibility: none``."""
    policy = old.compatibility
    checks: list[tuple[str, DataContract, DataContract, str, str]] = []
    if "backward" in _GUARANTEES[policy]:
        checks.append(("backward", new, old, "new", "old"))
    if "forward" in _GUARANTEES[policy]:
        checks.append(("forward", old, new, "old", "new"))
    out: list[DiffEntry] = []
    for direction, reader, writer, reader_name, writer_name in checks:
        label = f"{policy} ({direction} part)" if policy == "full" else policy
        for path, reason in _reads(reader, writer, reader_name, writer_name):
            out.append(DiffEntry(_BREAKING, path, f"violates compatibility: {label}: {reason}"))
    return out


def _apply_policy(entries: list[DiffEntry], violations: list[DiffEntry]) -> list[DiffEntry]:
    """*entries* with each violation merged into the entry at its path (made
    BREAKING, its message extended), or appended where there is none."""
    out = list(entries)
    index = {e.path: i for i, e in enumerate(out)}
    for v in violations:
        i = index.get(v.path)
        if i is None:
            index[v.path] = len(out)
            out.append(v)
        else:
            out[i] = DiffEntry(_BREAKING, v.path, f"{out[i].message}; {v.message}")
    return out


def diff_contracts(old: DataContract, new: DataContract) -> list[DiffEntry]:
    """Compare *old* and *new* contract versions.

    Returns every detected change, classified as BREAKING or NON_BREAKING
    for a consumer relying on *old*'s guarantees. Each entry's path is the
    dotted field path, with list items named by their identity
    (``schema.columns.amount.type``, ``quality.amount.min_value``,
    ``datasets.gl.location``) and whole rules by their name
    (``row_rules.R1``). Metadata, consumers and descriptions are reported
    as NON_BREAKING. Pure function: no I/O, no registry access.

    When *old* sets ``compatibility`` (backward, forward or full), every
    schema change that breaks that policy is BREAKING too, with a message
    starting ``violates compatibility:`` (see :func:`compatibility_violations`).
    """
    out: list[DiffEntry] = []
    _Walk(_Context(old, new), out).model(DataContract, old, new, "", "")
    return _apply_policy(out, compatibility_violations(old, new))
