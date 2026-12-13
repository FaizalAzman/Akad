"""Issue #63, part 2: `compatibility: backward | forward | full | none` in the
contract, enforced by `akad diff` on the schema section.

backward: the new contract accepts data written under the old one.
forward:  the old contract accepts data written under the new one.
full:     both. The old contract's value governs the change.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from akad.cli import app
from akad.differ import DiffSeverity, compatibility_violations, diff_contracts
from akad.models.contract import DataContract

B, NB = DiffSeverity.BREAKING, DiffSeverity.NON_BREAKING
runner = CliRunner()

BASE_COLUMNS: list[dict[str, Any]] = [
    {"name": "id", "type": "integer", "nullable": False},
    {"name": "ccy", "type": "string", "allowed_values": ["MYR", "USD"]},
    {"name": "at", "type": "timestamp"},
]


def _c(compatibility: str | None = None, columns: list[dict[str, Any]] | None = None, *,
       schema: bool = True, enforce: bool = False, **extra: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "x", "email": "x@example.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
        **extra,
    }
    if compatibility is not None:
        raw["compatibility"] = compatibility
    if schema:
        raw["schema"] = {"columns": BASE_COLUMNS if columns is None else columns,
                         "enforce_no_extra_columns": enforce}
    return DataContract.model_validate(raw)


def _with(name: str, **changes: Any) -> list[dict[str, Any]]:
    """BASE_COLUMNS with column *name* changed (None values remove a key)."""
    out = []
    for col in BASE_COLUMNS:
        col = dict(col)
        if col["name"] == name:
            col.update(changes)
            col = {k: v for k, v in col.items() if v is not None}
        out.append(col)
    return out


def _violations(policy: str, old_cols: Any = None, new_cols: Any = None, **kw: Any) -> list[tuple[str, str]]:
    old_kw = {k[4:]: v for k, v in kw.items() if k.startswith("old_")}
    new_kw = {k[4:]: v for k, v in kw.items() if k.startswith("new_")}
    entries = compatibility_violations(_c(policy, old_cols, **old_kw), _c(policy, new_cols, **new_kw))
    assert all(e.severity == B and "violates compatibility: " in e.message for e in entries)
    return [(e.path, e.message.split(": ", 2)[1]) for e in entries]


ADDED = [*BASE_COLUMNS, {"name": "region", "type": "string"}]
REMOVED = BASE_COLUMNS[:2]


# Each change, and whether it breaks backward / forward compatibility.
CASES: list[tuple[str, dict[str, Any], set[str], bool, bool]] = [
    # id, kwargs for _violations, paths, breaks backward, breaks forward
    ("add column", {"new_cols": ADDED}, {"schema.columns.region"}, True, False),
    ("add column, old refuses extras", {"new_cols": ADDED, "old_enforce": True, "new_enforce": True},
     {"schema.columns.region"}, True, True),
    ("remove column", {"new_cols": REMOVED}, {"schema.columns.at"}, False, True),
    ("remove column, new refuses extras", {"new_cols": REMOVED, "old_enforce": True, "new_enforce": True},
     {"schema.columns.at"}, True, True),
    ("integer -> long", {"new_cols": _with("id", type="long")}, set(), False, False),
    ("integer -> string", {"new_cols": _with("id", type="string")}, {"schema.columns.id.type"}, True, True),
    ("timestamp -> date (widen)", {"new_cols": _with("at", type="date")}, {"schema.columns.at.type"}, False, True),
    ("date -> timestamp (narrow)", {"old_cols": _with("at", type="date")}, {"schema.columns.at.type"}, True, False),
    ("timezone_aware set (narrow)", {"new_cols": _with("at", timezone_aware=True)},
     {"schema.columns.at.timezone_aware"}, True, False),
    ("timezone_aware flipped", {"old_cols": _with("at", timezone_aware=False),
                                "new_cols": _with("at", timezone_aware=True)},
     {"schema.columns.at.timezone_aware"}, True, True),
    ("nullable -> non-nullable", {"new_cols": _with("ccy", nullable=False)},
     {"schema.columns.ccy.nullable"}, True, False),
    ("non-nullable -> nullable", {"new_cols": _with("id", nullable=True)},
     {"schema.columns.id.nullable"}, False, True),
    ("allowed values added", {"new_cols": _with("ccy", allowed_values=["MYR", "USD", "SGD"])},
     {"schema.columns.ccy.allowed_values"}, False, True),
    ("allowed values removed", {"new_cols": _with("ccy", allowed_values=["MYR"])},
     {"schema.columns.ccy.allowed_values"}, True, False),
    ("allowed values limit dropped", {"new_cols": _with("ccy", allowed_values=None)},
     {"schema.columns.ccy.allowed_values"}, False, True),
    ("enforce_no_extra_columns on", {"new_enforce": True}, {"schema.enforce_no_extra_columns"}, True, False),
    ("enforce_no_extra_columns off", {"old_enforce": True}, {"schema.enforce_no_extra_columns"}, False, True),
    ("description only", {"new_cols": _with("id", description="the key")}, set(), False, False),
]


@pytest.mark.parametrize(("kw", "paths", "breaks_backward", "breaks_forward"), [c[1:] for c in CASES],
                         ids=[c[0] for c in CASES])
def test_each_change_against_each_policy(
    kw: dict[str, Any], paths: set[str], breaks_backward: bool, breaks_forward: bool,
) -> None:
    assert _violations("none", **kw) == []
    backward = _violations("backward", **kw)
    forward = _violations("forward", **kw)
    full = _violations("full", **kw)
    assert {p for p, _ in backward} == (paths if breaks_backward else set())
    assert {p for p, _ in forward} == (paths if breaks_forward else set())
    assert {p for p, _ in full} == (paths if breaks_backward or breaks_forward else set())
    assert all(label == "backward" for _, label in backward)
    assert all(label in ("full (backward part)", "full (forward part)") for _, label in full)


class TestSchemaSection:
    def test_adding_a_schema_section_breaks_backward(self) -> None:
        old, new = _c("backward", schema=False), _c("backward")
        paths = {e.path for e in compatibility_violations(old, new)}
        assert paths == {"schema.columns.id", "schema.columns.ccy", "schema.columns.at"}
        assert compatibility_violations(_c("forward", schema=False), new) == []

    def test_removing_a_schema_section_breaks_forward(self) -> None:
        assert compatibility_violations(_c("backward"), _c("backward", schema=False)) == []
        paths = {e.path for e in compatibility_violations(_c("forward"), _c("forward", schema=False))}
        assert paths == {"schema.columns.id", "schema.columns.ccy", "schema.columns.at"}

    def test_other_sections_are_not_judged_by_the_policy(self) -> None:
        old = _c("full", quality=[{"column": "id", "max_null_percentage": 0}])
        new = _c("full", quality=[{"column": "id", "max_null_percentage": 5}])
        assert compatibility_violations(old, new) == []


class TestDiff:
    def test_violation_is_merged_into_the_existing_entry(self) -> None:
        entries = diff_contracts(_c("backward"), _c("backward", ADDED))
        assert [(e.severity, e.path) for e in entries] == [(B, "schema.columns.region")]
        assert entries[0].message == (
            "column added; violates compatibility: backward: the new contract requires this column, and data "
            "written under the old contract may not have it"
        )

    def test_without_a_policy_the_diff_is_unchanged(self) -> None:
        entries = diff_contracts(_c(), _c(columns=ADDED))
        assert [(e.severity, e.path, e.message) for e in entries] == [(NB, "schema.columns.region", "column added")]

    def test_violation_without_a_base_entry_is_appended(self) -> None:
        # Old refuses extras, new does too: dropping `at` is breaking already (column removed);
        # under backward the new contract also refuses `at` in old data.
        entries = diff_contracts(_c("backward", enforce=True), _c("backward", REMOVED, enforce=True))
        assert [(e.severity, e.path) for e in entries] == [(B, "schema.columns.at")]
        assert "column removed; violates compatibility: backward" in entries[0].message

    def test_the_old_contracts_policy_governs(self) -> None:
        # Dropping the policy in the same change does not escape it.
        entries = diff_contracts(_c("backward"), _c("none", ADDED))
        assert {(e.severity, e.path) for e in entries} == {(B, "compatibility"), (B, "schema.columns.region")}
        # Setting a policy takes effect from the next version.
        assert {(e.severity, e.path) for e in diff_contracts(_c(), _c("backward", ADDED))} == {
            (NB, "compatibility"), (NB, "schema.columns.region"),
        }


@pytest.mark.parametrize(("old", "new", "severity"), [
    ("none", "backward", NB), ("none", "forward", NB), ("none", "full", NB),
    ("backward", "full", NB), ("forward", "full", NB),
    ("full", "backward", B), ("full", "forward", B), ("full", "none", B),
    ("backward", "none", B), ("forward", "none", B),
    ("backward", "forward", B), ("forward", "backward", B),
])
def test_changing_the_policy_itself(old: str, new: str, severity: DiffSeverity) -> None:
    entries = [e for e in diff_contracts(_c(old), _c(new)) if e.path == "compatibility"]
    assert len(entries) == 1 and entries[0].severity == severity
    word = "tightened" if severity == NB else "loosened"
    assert entries[0].message.startswith(f"{word} from {old!r} to {new!r}")


class TestModel:
    def test_default_is_none_and_not_serialised(self) -> None:
        c = _c()
        assert c.compatibility == "none"
        assert "compatibility" not in c.model_dump(by_alias=True)
        assert _c("full").model_dump(by_alias=True)["compatibility"] == "full"

    def test_unknown_value_is_refused(self) -> None:
        with pytest.raises(ValueError, match="compatibility"):
            _c("transitive")


class TestCli:
    def _write(self, tmp_path: Path, name: str, contract: DataContract) -> Path:
        path = tmp_path / name
        path.write_text(yaml.safe_dump(contract.model_dump(by_alias=True, mode="json")), encoding="utf-8")
        return path

    def test_violation_exits_1_with_the_policy_in_the_message(self, tmp_path: Path) -> None:
        old = self._write(tmp_path, "old.yaml", _c("full"))
        new = self._write(tmp_path, "new.yaml", _c("full", _with("ccy", allowed_values=["MYR", "USD", "SGD"])))
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(new)])
        assert result.exit_code == 1
        assert "BREAKING     schema.columns.ccy.allowed_values: now allows additional values: ['SGD']; " \
               "violates compatibility: full (forward part)" in result.output

    def test_compatible_change_exits_0(self, tmp_path: Path) -> None:
        old = self._write(tmp_path, "old.yaml", _c("forward"))
        new = self._write(tmp_path, "new.yaml", _c("forward", ADDED))
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(new)])
        assert result.exit_code == 0, result.output
