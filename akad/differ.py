"""Compare two contract versions and classify each change as breaking or
non-breaking for a consumer relying on the OLD contract's guarantees.

`akad diff` (see akad.cli) wraps this module for command-line use.

The rule applied throughout: loosening a producer guarantee is breaking
(a consumer that relied on the old, stricter guarantee may now fail);
tightening one is non-breaking (anything that satisfied the new, stricter
guarantee also satisfied the old, looser one). Any change to the definition
of an aggregate, reconciliation, temporal or transition rule, or to the
periods, is conservatively breaking, because strictness cannot be judged
statically.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from akad.models.contract import ColumnSpec, DataContract


class DiffSeverity(StrEnum):
    BREAKING     = "BREAKING"
    NON_BREAKING = "NON_BREAKING"


@dataclass
class DiffEntry:
    severity: DiffSeverity
    path:     str
    message:  str


def _bound_diff(
    path: str,
    old: float | None,
    new: float | None,
    *,
    higher_is_looser: bool,
) -> DiffEntry | None:
    """Compare an optional numeric bound.

    *higher_is_looser* is True for an upper-bound-style field (max_rows,
    max_value, max_age_hours — a bigger number permits more), and False for
    a lower-bound-style field (min_rows, min_value — a bigger number
    permits less).
    """
    if old == new:
        return None
    if old is None:
        bound = f"<= {new}" if higher_is_looser else f">= {new}"
        return DiffEntry(DiffSeverity.NON_BREAKING, path, f"added constraint ({bound})")
    if new is None:
        return DiffEntry(DiffSeverity.BREAKING, path, f"removed constraint (was {old})")

    loosened = (new > old) if higher_is_looser else (new < old)
    severity = DiffSeverity.BREAKING if loosened else DiffSeverity.NON_BREAKING
    return DiffEntry(severity, path, f"changed from {old} to {new}")


def _diff_column(path: str, old: ColumnSpec, new: ColumnSpec) -> list[DiffEntry]:
    entries: list[DiffEntry] = []

    if old.type != new.type:
        entries.append(DiffEntry(
            DiffSeverity.BREAKING, f"{path}.type",
            f"type changed from {old.type.value} to {new.type.value}",
        ))

    if old.nullable != new.nullable:
        if new.nullable:
            entries.append(DiffEntry(
                DiffSeverity.BREAKING, f"{path}.nullable", "became nullable (was guaranteed non-null)",
            ))
        else:
            entries.append(DiffEntry(
                DiffSeverity.NON_BREAKING, f"{path}.nullable", "became non-nullable (was nullable)",
            ))

    if old.allowed_values != new.allowed_values:
        old_set = set(old.allowed_values or [])
        new_set = set(new.allowed_values or [])
        added   = sorted(new_set - old_set, key=str)
        removed = sorted(old_set - new_set, key=str)
        if old.allowed_values is None:
            entries.append(DiffEntry(
                DiffSeverity.NON_BREAKING, f"{path}.allowed_values", f"added constraint: {sorted(new_set, key=str)}",
            ))
        elif new.allowed_values is None:
            entries.append(DiffEntry(
                DiffSeverity.BREAKING, f"{path}.allowed_values", "removed constraint (no longer limited to a fixed set)",
            ))
        elif added:
            entries.append(DiffEntry(
                DiffSeverity.BREAKING, f"{path}.allowed_values", f"now allows additional values: {added}",
            ))
        else:
            entries.append(DiffEntry(
                DiffSeverity.NON_BREAKING, f"{path}.allowed_values", f"no longer allows: {removed}",
            ))

    return entries


def _diff_schema(old: DataContract, new: DataContract) -> list[DiffEntry]:
    old_cols = {c.name: c for c in (old.schema_.columns if old.schema_ else [])}
    new_cols = {c.name: c for c in (new.schema_.columns if new.schema_ else [])}

    removed = [
        DiffEntry(DiffSeverity.BREAKING, f"schema.columns.{name}", "column removed")
        for name in sorted(old_cols.keys() - new_cols.keys())
    ]
    added = [
        DiffEntry(DiffSeverity.NON_BREAKING, f"schema.columns.{name}", "column added")
        for name in sorted(new_cols.keys() - old_cols.keys())
    ]
    changed = [
        entry
        for name in sorted(old_cols.keys() & new_cols.keys())
        for entry in _diff_column(f"schema.columns.{name}", old_cols[name], new_cols[name])
    ]
    extra: list[DiffEntry] = []
    old_strict = bool(old.schema_.enforce_no_extra_columns) if old.schema_ else False
    new_strict = bool(new.schema_.enforce_no_extra_columns) if new.schema_ else False
    if old_strict != new_strict:
        severity = DiffSeverity.BREAKING if old_strict and not new_strict else DiffSeverity.NON_BREAKING
        extra.append(DiffEntry(
            severity,
            "schema.enforce_no_extra_columns",
            f"changed from {old_strict} to {new_strict}",
        ))
    return [*removed, *added, *changed, *extra]


def _diff_volume(old: DataContract, new: DataContract) -> list[DiffEntry]:
    old_v, new_v = old.volume, new.volume
    old_min = old_v.min_rows if old_v else None
    new_min = new_v.min_rows if new_v else None
    old_max = old_v.max_rows if old_v else None
    new_max = new_v.max_rows if new_v else None

    entries = [
        _bound_diff("volume.min_rows", old_min, new_min, higher_is_looser=False),
        _bound_diff("volume.max_rows", old_max, new_max, higher_is_looser=True),
    ]
    return [e for e in entries if e is not None]


def _diff_freshness(old: DataContract, new: DataContract) -> list[DiffEntry]:
    old_age = old.freshness.max_age_hours if old.freshness else None
    new_age = new.freshness.max_age_hours if new.freshness else None
    e = _bound_diff("freshness.max_age_hours", old_age, new_age, higher_is_looser=True)
    entries = [e] if e else []
    # `unit` decides which instant each check_column value means, so any
    # change to it alters what is checked: conservatively breaking.
    if old.freshness and new.freshness and old.freshness.unit != new.freshness.unit:
        entries.append(DiffEntry(
            DiffSeverity.BREAKING, "freshness.unit",
            f"epoch unit changed from {old.freshness.unit} to {new.freshness.unit}",
        ))
    return entries


_QUALITY_BOUND_FIELDS = (
    ("max_null_percentage", True),
    ("max_duplicate_percentage", True),
    ("min_value", False),
    ("max_value", True),
)


def _diff_quality(old: DataContract, new: DataContract) -> list[DiffEntry]:
    old_rules = {r.column: r for r in old.quality}
    new_rules = {r.column: r for r in new.quality}

    removed = [
        DiffEntry(DiffSeverity.BREAKING, f"quality.{col}", "quality rule removed")
        for col in sorted(old_rules.keys() - new_rules.keys())
    ]
    added = [
        DiffEntry(DiffSeverity.NON_BREAKING, f"quality.{col}", "quality rule added")
        for col in sorted(new_rules.keys() - old_rules.keys())
    ]
    changed = [
        e
        for col in sorted(old_rules.keys() & new_rules.keys())
        for field, higher_is_looser in _QUALITY_BOUND_FIELDS
        if (e := _bound_diff(
            f"quality.{col}.{field}",
            getattr(old_rules[col], field), getattr(new_rules[col], field),
            higher_is_looser=higher_is_looser,
        )) is not None
    ]
    return [*removed, *added, *changed]


def _diff_business_rules(old: DataContract, new: DataContract) -> list[DiffEntry]:
    old_rules = {r.name: r for r in old.business_rules}
    new_rules = {r.name: r for r in new.business_rules}

    removed = [
        DiffEntry(DiffSeverity.BREAKING, f"business_rules.{name}", "business rule removed")
        for name in sorted(old_rules.keys() - new_rules.keys())
    ]
    added = [
        DiffEntry(DiffSeverity.NON_BREAKING, f"business_rules.{name}", "business rule added")
        for name in sorted(new_rules.keys() - old_rules.keys())
    ]
    # An expression's strictness can't be inferred statically, so any change
    # to an existing rule's logic is conservatively flagged as breaking —
    # better a false alarm a human dismisses than a silent gap in coverage.
    changed: list[DiffEntry] = []
    for name in sorted(old_rules.keys() & new_rules.keys()):
        o, n = old_rules[name], new_rules[name]
        path = f"business_rules.{name}"
        if o.expression != n.expression:
            changed.append(DiffEntry(
                DiffSeverity.BREAKING, path,
                f"expression changed from {o.expression!r} to {n.expression!r}",
            ))
            continue
        enforcement = sorted(
            f for f in _ENFORCEMENT_FIELDS if getattr(o, f) != getattr(n, f)
        )
        if enforcement:
            changed.append(DiffEntry(
                DiffSeverity.BREAKING, path, f"enforcement changed: {', '.join(enforcement)}",
            ))
            continue
        if o.source != n.source:
            changed.append(DiffEntry(DiffSeverity.NON_BREAKING, path, "source changed"))
        if o.key != n.key:
            # The key only names the reported rows: which rows pass is unchanged.
            changed.append(DiffEntry(
                DiffSeverity.NON_BREAKING, path, f"key changed from {o.key} to {n.key}",
            ))
    return [*removed, *added, *changed]


_ENFORCEMENT_FIELDS = ("severity", "override_column", "effective_from", "effective_to")

_RULE_SECTIONS = ("row_rules", "aggregate_rules", "reconciliation_rules", "temporal_rules", "transition_rules")


def _diff_rule_sections(old: DataContract, new: DataContract) -> list[DiffEntry]:
    entries: list[DiffEntry] = []
    for section in _RULE_SECTIONS:
        old_rules = {r.name: r for r in getattr(old, section)}
        new_rules = {r.name: r for r in getattr(new, section)}
        entries.extend(
            DiffEntry(DiffSeverity.BREAKING, f"{section}.{name}", "rule removed")
            for name in sorted(old_rules.keys() - new_rules.keys())
        )
        entries.extend(
            DiffEntry(DiffSeverity.NON_BREAKING, f"{section}.{name}", "rule added")
            for name in sorted(new_rules.keys() - old_rules.keys())
        )
        for name in sorted(old_rules.keys() & new_rules.keys()):
            o = old_rules[name].model_dump(mode="json", by_alias=True)
            n = new_rules[name].model_dump(mode="json", by_alias=True)
            for d in (o, n):
                d.pop("description", None)
                d.pop("source", None)
            path = f"{section}.{name}"
            # As with business-rule expressions, whether a changed expression,
            # measure, threshold, tolerance, key or effective date is looser or
            # stricter can't be judged statically, so any change is breaking.
            differing = sorted(k for k in o.keys() | n.keys() if o.get(k) != n.get(k))
            if differing:
                entries.append(DiffEntry(
                    DiffSeverity.BREAKING, path, f"definition changed: {', '.join(differing)}",
                ))
            elif (
                old_rules[name].model_dump(mode="json", by_alias=True)
                != new_rules[name].model_dump(mode="json", by_alias=True)
            ):
                entries.append(DiffEntry(
                    DiffSeverity.NON_BREAKING, path, "source or description changed",
                ))
    return entries


def _diff_datasets_and_periods(old: DataContract, new: DataContract) -> list[DiffEntry]:
    entries = [
        DiffEntry(DiffSeverity.BREAKING, f"datasets.{alias}", "dataset removed")
        for alias in sorted(old.datasets.keys() - new.datasets.keys())
    ]
    entries += [
        DiffEntry(DiffSeverity.NON_BREAKING, f"datasets.{alias}", "dataset added")
        for alias in sorted(new.datasets.keys() - old.datasets.keys())
    ]
    old_p = old.periods.model_dump(mode="json", by_alias=True) if old.periods else None
    new_p = new.periods.model_dump(mode="json", by_alias=True) if new.periods else None
    if old_p is None and new_p is not None:
        entries.append(DiffEntry(DiffSeverity.NON_BREAKING, "periods", "period definition added"))
    elif old_p is not None and new_p is None:
        entries.append(DiffEntry(DiffSeverity.BREAKING, "periods", "period definition removed"))
    elif old_p != new_p:
        entries.append(DiffEntry(DiffSeverity.BREAKING, "periods", "period definition changed"))
    return entries


def _diff_enforcement_and_dataset(old: DataContract, new: DataContract) -> list[DiffEntry]:
    entries: list[DiffEntry] = []
    if old.on_breach != new.on_breach:
        severity = (
            DiffSeverity.BREAKING
            if old.on_breach == "fail" and new.on_breach == "warn"
            else DiffSeverity.NON_BREAKING
        )
        entries.append(DiffEntry(
            severity, "on_breach", f"changed from {old.on_breach!r} to {new.on_breach!r}",
        ))
    for field in ("format", "location", "table_name"):
        old_val = getattr(old.dataset, field)
        new_val = getattr(new.dataset, field)
        if old_val != new_val:
            entries.append(DiffEntry(
                DiffSeverity.BREAKING,
                f"dataset.{field}",
                f"changed from {old_val!r} to {new_val!r}",
            ))
    return entries


def diff_contracts(old: DataContract, new: DataContract) -> list[DiffEntry]:
    """Compare *old* and *new* contract versions.

    Returns every detected change, classified as BREAKING or NON_BREAKING
    for a consumer relying on *old*'s guarantees. Pure function — no I/O,
    no registry access. Metadata, notifications, and consumer lists are not
    compared — they don't affect what the data looks like to a consumer.
    """
    return [
        *_diff_enforcement_and_dataset(old, new),
        *_diff_schema(old, new),
        *_diff_volume(old, new),
        *_diff_freshness(old, new),
        *_diff_quality(old, new),
        *_diff_business_rules(old, new),
        *_diff_rule_sections(old, new),
        *_diff_datasets_and_periods(old, new),
    ]
