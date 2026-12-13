"""Issue #67: custom checks named in YAML (``custom_checks``), registered with
``register_check`` or an ``akad.checks`` entry point."""
from __future__ import annotations

import importlib.metadata
import logging
from pathlib import Path
from typing import Any, ClassVar

import jsonschema
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import akad
from akad import checks
from akad.checks import (
    CheckData,
    CheckParams,
    CustomCheck,
    register_check,
    registered_checks,
    unregister_check,
)
from akad.contract_loader import load_contract
from akad.differ import DiffSeverity, diff_contracts
from akad.engine import validate, validate_dataframe
from akad.errors import ContractLoadError
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from akad.read_plan import read_plan
from akad.result_schema import load_result_schema
from akad.schema import contract_json_schema
from akad.sdk import DataContractValidator
from akad.secrets import redact_result, redaction_scope

B, NB = DiffSeverity.BREAKING, DiffSeverity.NON_BREAKING

HEAD = """\
apiVersion: datacontract/v1
kind: DataContract
metadata: {name: c, version: "1.0.0", owner: {team: t, email: t@example.com}}
dataset: {format: parquet, location: x.parquet}
"""


# ── example checks ───────────────────────────────────────────────────────────

class MinTotalParams(CheckParams):
    column: str
    min_total: float = 0.0


class MinTotal(CustomCheck):
    """The sum of a column is at least min_total."""

    Params = MinTotalParams

    def required_columns(self) -> set[str] | None:
        return {self.params.column}  # type: ignore[attr-defined]

    def run(self, data: CheckData) -> ClauseResult:
        p: Any = self.params
        total = float(data.df[p.column].sum())
        return self.result(
            total >= p.min_total,
            expected={"min_total": p.min_total},
            observed={"total": total},
            message=f"total {total} is below {p.min_total}",
            target=p.column,
        )


class RowCount(CustomCheck):
    """Reads no column; records what it saw."""

    columns: ClassVar[tuple[str, ...]] = ()
    seen: ClassVar[list[CheckData]] = []

    def run(self, data: CheckData) -> ClauseResult:
        RowCount.seen.append(data)
        return self.result(True, expected={}, observed={"rows": len(data.df)})


class ColumnsParams(CheckParams):
    columns: list[str]


class SeesColumns(CustomCheck):
    Params = ColumnsParams
    seen: ClassVar[list[list[str]]] = []

    def run(self, data: CheckData) -> ClauseResult:
        SeesColumns.seen.append(list(data.df.columns))
        return self.result(True, expected={}, observed={})


class Undeclared(CustomCheck):
    seen: ClassVar[list[list[str]]] = []

    def run(self, data: CheckData) -> ClauseResult:
        Undeclared.seen.append(list(data.df.columns))
        return self.result(True, expected={}, observed={})


class Boom(CustomCheck):
    columns: ClassVar[tuple[str, ...]] = ()

    def run(self, _data: CheckData) -> ClauseResult:
        raise RuntimeError("secret value 4111-1111 leaked")


class Returns(CustomCheck):
    """Returns whatever Params.value says (set by the test through the class)."""

    columns: ClassVar[tuple[str, ...]] = ()
    value: ClassVar[Any] = None

    def run(self, _data: CheckData) -> Any:
        return Returns.value


class BadParamsModel(CustomCheck):
    class Params(CheckParams):
        on_fail: str = "x"

    def run(self, _data: CheckData) -> ClauseResult:
        raise AssertionError


_EXAMPLES: dict[str, type[CustomCheck]] = {
    "min_total": MinTotal, "row_count": RowCount, "sees_columns": SeesColumns,
    "undeclared": Undeclared, "boom": Boom, "returns": Returns,
}


@pytest.fixture(autouse=True)
def _registered():
    for name, cls in _EXAMPLES.items():
        register_check(name, cls)
    RowCount.seen.clear()
    SeesColumns.seen.clear()
    Undeclared.seen.clear()
    Returns.value = None
    yield
    for name in [*_EXAMPLES, "from_ep", "broken_ep", "not_a_check"]:
        unregister_check(name)


def _contract(*checks_: dict[str, Any], **extra: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
        "custom_checks": list(checks_),
        **extra,
    }
    return DataContract.model_validate(raw)


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "c.yaml"
    path.write_text(text, encoding="utf-8")
    return path


DF = pd.DataFrame({"id": [1, 2, 3], "amount": [10.0, 20.0, -5.0], "other": ["a", "b", "c"]})


def _clauses(result: Any, prefix: str = "custom.") -> list[ClauseResult]:
    return [c for c in result.clause_results if c.clause_type.startswith(prefix)]


# ── registry ─────────────────────────────────────────────────────────────────

class TestRegistry:
    def test_register_and_list(self):
        assert {"min_total", "row_count"} <= set(registered_checks())
        assert checks.get_check("min_total") is MinTotal

    def test_public_api(self):
        for name in ("CustomCheck", "CheckParams", "CheckData", "register_check", "unregister_check",
                     "registered_checks"):
            assert name in akad.__all__
        assert akad.CustomCheck is CustomCheck

    def test_unregister(self):
        unregister_check("min_total")
        assert "min_total" not in registered_checks()
        with pytest.raises(ValueError, match="unknown custom check type 'min_total'"):
            checks.get_check("min_total")

    def test_register_refuses_a_non_check(self):
        with pytest.raises(TypeError, match=r"subclass of akad\.checks\.CustomCheck"):
            register_check("x", dict)  # type: ignore[arg-type]

    @pytest.mark.parametrize("name", ["", " ", "has space", "1abc", "a/b"])
    def test_register_refuses_a_bad_name(self, name):
        with pytest.raises(ValueError, match="not valid"):
            register_check(name, MinTotal)

    def test_params_may_not_use_reserved_keys(self):
        with pytest.raises(ValueError, match="cannot have a field named on_fail"):
            register_check("bad", BadParamsModel)


class _FakeEntryPoints:
    """Stands in for importlib.metadata.entry_points: records which entry points are loaded."""

    def __init__(self, points: dict[str, str]):
        self.points = [importlib.metadata.EntryPoint(n, v, checks.ENTRY_POINT_GROUP) for n, v in points.items()]
        self.loaded: list[str] = []
        self.calls = 0

    def __call__(self, *, group: str) -> list[Any]:
        self.calls += 1
        assert group == checks.ENTRY_POINT_GROUP
        fake = self

        class _Point:
            def __init__(self, ep: importlib.metadata.EntryPoint):
                self.name, self.value, self._ep = ep.name, ep.value, ep

            def load(self) -> Any:
                fake.loaded.append(self.name)
                return self._ep.load()

        return [_Point(ep) for ep in self.points]


@pytest.fixture
def entry_points(monkeypatch):
    fake = _FakeEntryPoints({
        "from_ep": f"{__name__}:MinTotal",
        "broken_ep": "akad_no_such_module_xyz:Check",
        "not_a_check": f"{__name__}:MinTotalParams",
    })
    monkeypatch.setattr(importlib.metadata, "entry_points", fake)
    return fake


class TestEntryPoints:
    def test_entry_point_names_are_listed_without_loading(self, entry_points):
        assert {"from_ep", "broken_ep", "not_a_check"} <= set(registered_checks())
        assert entry_points.loaded == []

    def test_contract_loads_only_the_entry_point_it_names(self, entry_points, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: from_ep, column: amount}]\n")
        contract = load_contract(path)
        assert entry_points.loaded == ["from_ep"]   # the broken one is never imported
        result = validate_dataframe(DF, contract)
        assert [(c.clause_type, c.status) for c in _clauses(result)] == [("custom.from_ep", ClauseStatus.PASS)]
        # loaded once, then cached
        load_contract(path)
        assert entry_points.loaded == ["from_ep"]

    @pytest.mark.usefixtures("entry_points")
    def test_a_broken_entry_point_is_a_load_error(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: broken_ep}]\n")
        with pytest.raises(ContractLoadError) as exc:
            load_contract(path)
        assert "custom_checks[0]: custom check type 'broken_ep': entry point 'akad_no_such_module_xyz:Check' " \
               "could not be loaded (ModuleNotFoundError" in str(exc.value)

    @pytest.mark.usefixtures("entry_points")
    def test_an_entry_point_that_is_not_a_check_is_a_load_error(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: not_a_check}]\n")
        with pytest.raises(ContractLoadError, match=r"is not a subclass of akad\.checks\.CustomCheck"):
            load_contract(path)

    def test_register_check_wins_over_an_entry_point(self, entry_points):
        register_check("from_ep", RowCount)
        assert checks.get_check("from_ep") is RowCount
        assert entry_points.loaded == []
        assert entry_points.calls == 0

    def test_a_failing_entry_point_listing_does_not_crash(self, monkeypatch):
        def broken(**_kw: Any) -> Any:
            raise RuntimeError("bad metadata")

        monkeypatch.setattr(importlib.metadata, "entry_points", broken)
        assert "min_total" in registered_checks()


# ── loading contracts ────────────────────────────────────────────────────────

class TestLoading:
    def test_valid_contract_loads_with_validated_params(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks:\n  - {type: min_total, name: positive, column: amount, "
                                       "min_total: 5, on_fail: warn}\n")
        contract = load_contract(path)
        spec = contract.custom_checks[0]
        assert (spec.type, spec.name, spec.on_fail, spec.check_id) == ("min_total", "positive", "warn", "positive")
        assert spec.params == {"column": "amount", "min_total": 5}
        check = spec.check()
        assert isinstance(check, MinTotal)
        assert check.params == MinTotalParams(column="amount", min_total=5.0)

    def test_unknown_type_names_the_registered_types(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: no_such_check}]\n")
        with pytest.raises(ContractLoadError) as exc:
            load_contract(path)
        message = str(exc.value)
        assert f"{path}: custom_checks[0]: unknown custom check type 'no_such_check'; registered types: " in message
        assert "min_total" in message and "row_count" in message
        assert "akad.register_check()" in message

    def test_bad_param_value_gives_the_pydantic_problem(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: min_total, column: amount, min_total: lots}]\n")
        with pytest.raises(ContractLoadError) as exc:
            load_contract(path)
        assert str(exc.value) == (
            f"{path}: custom_checks[0]: custom check 'min_total' (type: min_total): "
            "min_total: expected a number; got 'lots'"
        )

    def test_missing_and_unknown_params_are_errors(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: min_total, name: n, colum: amount}]\n")
        with pytest.raises(ContractLoadError) as exc:
            load_contract(path)
        message = str(exc.value)
        assert "custom_checks[0]: custom check 'n' (type: min_total):" in message
        assert "column: required key is missing" in message
        assert "colum: Extra inputs are not permitted" in message

    def test_missing_type_is_an_error(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{column: amount}]\n")
        with pytest.raises(ContractLoadError, match=r"custom_checks\[0\]\.type: required key is missing"):
            load_contract(path)

    def test_strict_unknown_keys_still_apply_to_the_rest_of_the_contract(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 1}\n"
                                       "custom_checks: [{type: min_total, column: amount}]\n")
        with pytest.raises(ContractLoadError) as exc:
            load_contract(path)
        assert "freshnes: unknown key; did you mean 'freshness'?" in str(exc.value)
        assert "custom_checks" not in str(exc.value)

    def test_params_are_not_reported_as_unknown_contract_keys(self, tmp_path, recwarn):
        load_contract(_write(tmp_path, HEAD + "custom_checks: [{type: min_total, column: amount}]\n"))
        assert not [w for w in recwarn if issubclass(w.category, akad.UnknownContractKeyWarning)]

    def test_names_must_be_unique_and_not_empty(self):
        with pytest.raises(ValueError, match="custom_checks: names must be unique, repeated: 'a'"):
            _contract({"type": "row_count", "name": "a"}, {"type": "boom", "name": "a"})
        with pytest.raises(ValueError, match="name must not be empty"):
            _contract({"type": "row_count", "name": " "})

    def test_unnamed_checks_of_one_type_may_repeat(self):
        contract = _contract({"type": "min_total", "column": "amount"}, {"type": "min_total", "column": "id"})
        assert [c.check_id for c in contract.custom_checks] == ["min_total", "min_total"]

    def test_round_trips_through_model_dump(self):
        contract = _contract({"type": "min_total", "column": "amount", "min_total": 1}, {"type": "row_count"})
        dumped = contract.model_dump(by_alias=True)
        assert dumped["custom_checks"] == [
            {"type": "min_total", "column": "amount", "min_total": 1}, {"type": "row_count"},
        ]
        again = DataContract.model_validate(dumped)
        assert diff_contracts(contract, again) == []
        assert again.custom_checks[1].check().columns == ()

    def test_a_contract_without_custom_checks_dumps_as_before(self):
        dumped = _contract().model_dump(by_alias=True)
        assert "custom_checks" not in dumped


class TestJsonSchema:
    def test_items_are_open_objects_that_require_type(self):
        schema = contract_json_schema()
        item = schema["$defs"]["CustomCheckSpec"]
        assert item["required"] == ["type"]
        assert item["additionalProperties"] is True
        assert set(item["properties"]) == {"type", "name", "on_fail"}
        assert schema["$defs"]["FreshnessSpec"]["additionalProperties"] is False

    def test_contract_with_params_validates(self):
        contract = _contract({"type": "min_total", "column": "amount", "min_total": 2, "on_fail": "warn"})
        data = contract.model_dump(by_alias=True, mode="json")
        jsonschema.validate(data, contract_json_schema())
        data["custom_checks"].append({"column": "x"})
        with pytest.raises(jsonschema.ValidationError, match="'type' is a required property"):
            jsonschema.validate(data, contract_json_schema())


# ── running ──────────────────────────────────────────────────────────────────

class TestRunning:
    def test_pass_and_fail(self):
        contract = _contract(
            {"type": "min_total", "column": "amount", "min_total": 0},
            {"type": "min_total", "name": "big", "column": "amount", "min_total": 100},
        )
        result = validate_dataframe(DF, contract)
        assert result.overall_status == OverallStatus.BREACH
        got = [(c.clause_type, c.clause_target, c.status, c.expected, c.observed) for c in _clauses(result)]
        assert got == [
            ("custom.min_total", "amount", ClauseStatus.PASS, {"min_total": 0.0}, {"total": 25.0}),
            ("custom.min_total", "amount", ClauseStatus.FAIL, {"min_total": 100.0}, {"total": 25.0}),
        ]
        assert _clauses(result)[1].message == "total 25.0 is below 100.0"

    def test_on_fail_warn_gives_warn_and_no_breach(self):
        contract = _contract({"type": "min_total", "column": "amount", "min_total": 100, "on_fail": "warn"})
        result = validate_dataframe(DF, contract)
        assert [c.status for c in _clauses(result)] == [ClauseStatus.WARN]
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_on_fail_warn_leaves_errors_alone(self):
        result = validate_dataframe(DF, _contract({"type": "boom", "on_fail": "warn"}))
        assert [c.status for c in _clauses(result)] == [ClauseStatus.ERROR]
        assert result.overall_status == OverallStatus.ERROR

    def test_default_target_is_the_name_or_type(self):
        contract = _contract({"type": "row_count"}, {"type": "row_count", "name": "count2"})
        assert [c.clause_target for c in _clauses(validate_dataframe(DF, contract))] == ["row_count", "count2"]

    def test_check_sees_contract_and_batch(self):
        contract = _contract({"type": "row_count"}, periods={"column": "p"})
        df = pd.DataFrame({"p": ["2024-01", "2024-02", "2024-02"], "x": [1, 2, 3]})
        validate_dataframe(df, contract, periods="2024-02")
        data = RowCount.seen[0]
        assert data.contract is contract
        assert len(data.df) == 2
        assert data.table is None   # pandas input

    def test_check_sees_arrow_input(self):
        table = pa.table({"id": [1, 2], "amount": [1.0, 2.0]})
        validate_dataframe(table, _contract({"type": "row_count"}))
        assert RowCount.seen[0].table is not None
        assert RowCount.seen[0].table.equals(table)

    def test_extra_validators_still_run_after_custom_checks(self):
        class Extra(akad.Validator):
            def validate(self, _df, _contract, _reader_last_modified):
                return [ClauseResult("extra", None, ClauseStatus.PASS, {}, {}, "")]

        result = validate_dataframe(DF, _contract({"type": "row_count"}), extra_validators=[Extra()])
        types = [c.clause_type for c in result.clause_results]
        assert types.index("custom.row_count") < types.index("extra")

    def test_sdk_runs_custom_checks_from_a_contract_file(self, tmp_path):
        path = _write(tmp_path, HEAD + "custom_checks: [{type: min_total, column: amount, min_total: 100}]\n")
        result = DataContractValidator(contract_path=path).validate_dataframe(DF)
        assert result.overall_status == OverallStatus.BREACH

    def test_result_matches_the_result_schema(self):
        Returns.value = ClauseResult("x", None, ClauseStatus.SKIPPED, None, None, "not today")
        contract = _contract({"type": "min_total", "column": "amount", "min_total": 100},
                             {"type": "boom"}, {"type": "returns"})
        result = validate_dataframe(DF, contract)
        schema = load_result_schema()
        jsonschema.validate(result.to_dict(), schema)
        jsonschema.validate(redact_result(result).to_dict(), schema)


class TestIsolation:
    def test_exception_becomes_an_error_clause_and_the_run_goes_on(self, caplog):
        contract = _contract({"type": "boom", "name": "exploder"}, {"type": "row_count"})
        with caplog.at_level(logging.WARNING, logger="akad.checks"):
            result = validate_dataframe(DF, contract)
        boom, count = _clauses(result)
        assert (boom.clause_type, boom.clause_target, boom.status) == ("custom.boom", "exploder", ClauseStatus.ERROR)
        assert boom.observed == {"error": "custom check raised an exception"}
        assert boom.message == "custom check 'exploder' raised RuntimeError: secret value 4111-1111 leaked"
        assert count.status == ClauseStatus.PASS
        assert result.overall_status == OverallStatus.ERROR
        assert "raised RuntimeError" in caplog.text

    def test_exception_message_is_redacted_when_redaction_is_on(self, caplog):
        with redaction_scope(True), caplog.at_level(logging.WARNING, logger="akad.checks"):
            result = validate_dataframe(DF, _contract({"type": "boom"}))
        clause = _clauses(result)[0]
        assert clause.message == "custom check 'boom' raised RuntimeError: [REDACTED]"
        assert "4111" not in caplog.text

    def test_redact_result_masks_custom_clauses(self):
        result = validate_dataframe(DF, _contract({"type": "min_total", "column": "amount", "min_total": 100}))
        clause = _clauses(redact_result(result))[0]
        assert clause.observed == "[REDACTED]"
        assert "25" not in clause.message

    def test_sdk_redaction_covers_the_exception_message(self):
        contract = _contract({"type": "boom"})
        result = DataContractValidator(contract=contract, redact_values=True).validate_dataframe(DF)
        assert "4111" not in str(result.to_dict())

    @pytest.mark.parametrize(("value", "detail"), [
        (None, "expected a ClauseResult or a list of them, got NoneType"),
        ({"status": "PASS"}, "expected a ClauseResult or a list of them, got dict"),
        ("PASS", "expected a ClauseResult or a list of them, got str"),
        (42, "expected a ClauseResult or a list of them, got int"),
        ([], "no clause result (return at least one)"),
        (["PASS"], "expected a ClauseResult, got str"),
        (ClauseResult("x", None, "MAYBE", {}, {}, ""), "status 'MAYBE' is not a ClauseStatus"),  # type: ignore[arg-type]
        (ClauseResult("x", None, ClauseStatus.FAIL, 5, {}, ""), "expected must be a dict (a JSON object), got int"),
        (ClauseResult("x", None, ClauseStatus.FAIL, {}, [1], ""), "observed must be a dict (a JSON object), got list"),
        (ClauseResult("x", None, ClauseStatus.FAIL, {}, {}, 7), "message must be text, got int"),  # type: ignore[arg-type]
        (ClauseResult("x", 3, ClauseStatus.FAIL, {}, {}, ""), "clause_target must be text or None, got int"),  # type: ignore[arg-type]
        (ClauseResult("x", None, ClauseStatus.FAIL, {}, {}, "", violating_keys=[1]),  # type: ignore[list-item]
         "violating_keys must be a list of dicts or None"),
    ])
    def test_malformed_result_becomes_an_error_clause(self, value, detail):
        Returns.value = value
        result = validate_dataframe(DF, _contract({"type": "returns"}, {"type": "row_count"}))
        bad, count = _clauses(result)
        assert (bad.clause_type, bad.status) == ("custom.returns", ClauseStatus.ERROR)
        assert bad.observed == {"error": "custom check returned a malformed result"}
        assert bad.message == f"custom check 'returns' returned a malformed result: {detail}"
        assert count.status == ClauseStatus.PASS

    def test_a_generator_of_clauses_is_accepted(self):
        Returns.value = (ClauseResult("x", None, ClauseStatus.PASS, {}, {}, "") for _ in range(2))
        result = validate_dataframe(DF, _contract({"type": "returns"}))
        assert [c.status for c in _clauses(result)] == [ClauseStatus.PASS, ClauseStatus.PASS]

    def test_results_are_normalised(self):
        Returns.value = [
            ClauseResult("schema.column_exists", None, ClauseStatus.FAIL, None, None, "m"),
            ClauseResult("custom.returns.sub", "col", ClauseStatus.ERROR, {}, {}, "it broke"),
            ClauseResult("x", None, ClauseStatus.SKIPPED, {}, {"reason": "own"}, "r"),
            ClauseResult("x", None, ClauseStatus.SKIPPED, {}, {}, ""),
        ]
        result = validate_dataframe(DF, _contract({"type": "returns"}))
        got = [(c.clause_type, c.clause_target, c.status, c.expected, c.observed) for c in _clauses(result)]
        assert got == [
            # a plugin cannot report as a built-in clause type
            ("custom.returns", "returns", ClauseStatus.FAIL, {}, {}),
            ("custom.returns.sub", "col", ClauseStatus.ERROR, {}, {"error": "it broke"}),
            ("custom.returns", "returns", ClauseStatus.SKIPPED, {}, {"reason": "own"}),
            ("custom.returns", "returns", ClauseStatus.SKIPPED, {}, {"reason": "custom check skipped"}),
        ]

    def test_failing_required_columns_reads_every_column(self):
        class BadColumns(CustomCheck):
            def required_columns(self) -> set[str] | None:
                raise RuntimeError("nope")

            def run(self, _data: CheckData) -> ClauseResult:
                return self.result(True, expected={}, observed={})

        register_check("bad_columns", BadColumns)
        try:
            contract = _contract({"type": "bad_columns"}, schema={"columns": [{"name": "id", "type": "integer"}]})
            assert read_plan(contract).primary is None
        finally:
            unregister_check("bad_columns")


# ── read plan ────────────────────────────────────────────────────────────────

class TestReadPlan:
    SCHEMA: ClassVar[dict[str, Any]] = {"columns": [{"name": "id", "type": "integer"}]}

    def test_declared_columns_are_added(self):
        contract = _contract({"type": "min_total", "column": "amount"}, schema=self.SCHEMA)
        assert read_plan(contract).primary == {"id", "amount"}

    def test_class_attribute_columns(self):
        assert read_plan(_contract({"type": "row_count"}, schema=self.SCHEMA)).primary == {"id"}

    def test_columns_parameter(self):
        contract = _contract({"type": "sees_columns", "columns": ["other"]}, schema=self.SCHEMA)
        assert read_plan(contract).primary == {"id", "other"}

    def test_undeclared_columns_read_everything(self):
        assert read_plan(_contract({"type": "undeclared"}, schema=self.SCHEMA)).primary is None

    def test_parquet_reads_only_declared_columns(self, tmp_path):
        path = tmp_path / "d.parquet"
        pq.write_table(pa.Table.from_pandas(DF, preserve_index=False), path)
        contract = _contract(
            {"type": "sees_columns", "columns": ["other"]},
            schema=self.SCHEMA, dataset={"format": "parquet", "location": str(path)},
        )
        result = validate(contract)
        assert result.overall_status == OverallStatus.COMPLIANT
        assert sorted(SeesColumns.seen[0]) == ["id", "other"]

    def test_parquet_reads_every_column_for_an_undeclared_check(self, tmp_path):
        path = tmp_path / "d.parquet"
        pq.write_table(pa.Table.from_pandas(DF, preserve_index=False), path)
        contract = _contract(
            {"type": "undeclared"}, schema=self.SCHEMA, dataset={"format": "parquet", "location": str(path)},
        )
        validate(contract)
        assert sorted(Undeclared.seen[0]) == ["amount", "id", "other"]


# ── differ ───────────────────────────────────────────────────────────────────

def _diff(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [(e.severity, e.path, e.message) for e in diff_contracts(_contract(*old), _contract(*new))]


class TestDiffer:
    CHECK: ClassVar[dict[str, Any]] = {"type": "min_total", "name": "pos", "column": "amount", "min_total": 0}

    def test_adding_a_check_is_non_breaking(self):
        assert _diff([], [self.CHECK]) == [(NB, "custom_checks.pos", "custom check added")]

    def test_removing_a_check_is_breaking(self):
        assert _diff([self.CHECK], []) == [(B, "custom_checks.pos", "custom check removed")]

    def test_changing_params_is_breaking_either_way(self):
        tighter = {**self.CHECK, "min_total": 10}
        assert _diff([self.CHECK], [tighter]) == [(B, "custom_checks.pos", "parameters changed: min_total")]
        assert _diff([tighter], [self.CHECK]) == [(B, "custom_checks.pos", "parameters changed: min_total")]

    def test_adding_or_removing_a_param_is_breaking(self):
        without = {k: v for k, v in self.CHECK.items() if k != "min_total"}
        assert _diff([without], [self.CHECK]) == [(B, "custom_checks.pos", "parameters changed: min_total")]

    def test_on_fail_to_warn_is_breaking_and_back_is_not(self):
        warn = {**self.CHECK, "on_fail": "warn"}
        assert _diff([self.CHECK], [warn])[0][:2] == (B, "custom_checks.pos.on_fail")
        assert _diff([warn], [self.CHECK])[0][:2] == (NB, "custom_checks.pos.on_fail")

    def test_changing_the_type_of_a_named_check_is_breaking(self):
        assert _diff([{"type": "row_count", "name": "n"}], [{"type": "undeclared", "name": "n"}]) == [
            (B, "custom_checks.n.type", "check type changed from row_count to undeclared")]

    def test_unchanged_checks_give_no_entries(self):
        assert _diff([self.CHECK, {"type": "row_count"}], [{"type": "row_count"}, self.CHECK]) == []

    def test_unnamed_checks_are_matched_by_type(self):
        a = {"type": "min_total", "column": "amount"}
        b = {"type": "min_total", "column": "id"}
        assert _diff([a, b], [a]) == [(B, "custom_checks.min_total[2]", "custom check removed")]
        assert _diff([a], [a, b]) == [(NB, "custom_checks.min_total[2]", "custom check added")]


# ── failed rows and split (#59) ──────────────────────────────────────────────

class TestFailedRows:
    CONTRACT: ClassVar[dict[str, Any]] = {"type": "min_total", "name": "big", "column": "amount", "min_total": 100}

    def test_split_does_not_move_rows_for_a_custom_check(self):
        validator = DataContractValidator(contract=_contract(self.CONTRACT))
        valid, invalid, result = validator.split(DF)
        assert len(valid) == len(DF) and len(invalid) == 0
        assert [c.status for c in _clauses(result)] == [ClauseStatus.FAIL]

    def test_export_lists_a_custom_check_as_not_row_level(self, tmp_path):
        import json

        from akad.failed_rows import manifest_path

        result = DataContractValidator(contract=_contract(self.CONTRACT), failed_rows_dir=tmp_path) \
            .validate_dataframe(DF)
        manifest = json.loads(manifest_path(tmp_path, result.run_id).read_text(encoding="utf-8"))
        assert manifest["files"] == []
        assert {e["clause"]: e["reason"] for e in manifest["not_listed"]} == {
            "custom.min_total(amount)": "not a row-level check"}
