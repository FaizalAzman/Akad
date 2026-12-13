"""Issue #68: the optional Airflow, Dagster, OpenLineage and OpenTelemetry
adapters in ``akad.integrations``.

Airflow and Dagster are never installed in the test environments (Akad has
no extra for them), so their modules are replaced by small fakes in
``sys.modules`` that record what the adapter does. OpenTelemetry is tested
with the SDK's in-memory exporter (a dev dependency); the OpenLineage client
is faked, and also tested for real when it is installed (the lowest-direct
and extras CI jobs install the ``[openlineage]`` extra).
"""
from __future__ import annotations

import importlib
import subprocess
import sys
import textwrap
import types
from enum import Enum
from pathlib import Path
from typing import Any

import jsonschema
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from akad.integrations._optional import import_optional
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from akad.sdk import DataContractBreachError, DataContractValidator
from tests.conftest import make_validation_result


def _raw(location: str = "unused", **sections: Any) -> dict[str, Any]:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "orders", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": location},
        **sections,
    }


_MIN_AMOUNT = {"quality": [{"column": "amount", "min_value": 0}]}


@pytest.fixture
def orders(tmp_path: Path) -> dict[str, Path]:
    """Two Parquet files (good and bad amounts) and a contract whose
    location is a placeholder, so tests pass the location they want."""
    good, bad = tmp_path / "good.parquet", tmp_path / "bad.parquet"
    pq.write_table(pa.table({"amount": [1.0, 2.0]}), good)
    pq.write_table(pa.table({"amount": [1.0, -98765.25]}), bad)
    contract = tmp_path / "orders.yaml"
    contract.write_text(yaml.safe_dump(_raw(**_MIN_AMOUNT)), encoding="utf-8")
    warn = tmp_path / "orders_warn.yaml"
    warn.write_text(
        yaml.safe_dump(_raw(quality=[{"column": "amount", "min_value": 0, "on_fail": "warn"}])), encoding="utf-8",
    )
    return {"good": good, "bad": bad, "contract": contract, "warn_contract": warn, "missing": tmp_path / "no.parquet"}


def _fresh_import(monkeypatch: pytest.MonkeyPatch, name: str) -> Any:
    """Import *name* again (with the fakes now in sys.modules); the module
    is taken out again when the test ends."""
    monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module(name)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _module(name: str, **attrs: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


# ─── import isolation ────────────────────────────────────────────────────────

def test_import_akad_imports_no_optional_integration_library() -> None:
    script = textwrap.dedent("""
        import sys
        import akad, akad.testing, akad.integrations
        roots = {"airflow", "dagster", "openlineage", "opentelemetry", "pytest", "_akad_pytestplugin"}
        print(sorted(m for m in sys.modules if m.split(".")[0] in roots))
    """)
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script], capture_output=True, text=True, check=False, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"


def test_import_optional_names_the_feature_and_the_install_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "some_missing_lib", None)
    with pytest.raises(ImportError, match=r"thing needs the 'some_missing_lib' module, which is not installed\. pip"):
        import_optional("some_missing_lib", feature="thing", install="pip install it")


# ─── Airflow ─────────────────────────────────────────────────────────────────

class _FakeAirflowError(Exception):
    pass


class _FakeBaseOperator:
    def __init__(self, *, task_id: str, do_xcom_push: bool = True, **kwargs: Any) -> None:
        self.task_id = task_id
        self.do_xcom_push = do_xcom_push
        self.extra = kwargs


class _FakeTaskInstance:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, Any]] = []

    def xcom_push(self, key: str, value: Any) -> None:
        self.pushed.append((key, value))


@pytest.fixture
def airflow(monkeypatch: pytest.MonkeyPatch) -> Any:
    """akad.integrations.airflow on a fake Airflow 3 (airflow.sdk)."""
    monkeypatch.setitem(sys.modules, "airflow", _module("airflow"))
    monkeypatch.setitem(sys.modules, "airflow.sdk", _module("airflow.sdk", BaseOperator=_FakeBaseOperator))
    monkeypatch.setitem(
        sys.modules, "airflow.exceptions", _module("airflow.exceptions", AirflowException=_FakeAirflowError),
    )
    return _fresh_import(monkeypatch, "akad.integrations.airflow")


def _execute(operator: Any) -> tuple[Any, _FakeTaskInstance]:
    ti = _FakeTaskInstance()
    return operator.execute({"ti": ti}), ti


class TestAirflowOperator:
    def test_contract_location_and_periods_are_templated(self, airflow: Any) -> None:
        assert set(airflow.AkadValidateOperator.template_fields) == {"contract_path", "location", "periods"}
        # no template_ext: a contract path ending in .yaml is not rendered as a Jinja file
        assert not getattr(airflow.AkadValidateOperator, "template_ext", ())

    def test_compliant_run_returns_the_result_as_xcom(self, airflow: Any, orders: dict[str, Path]) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["contract"], location=str(orders["good"]), on_breach="fail",
        )
        value, ti = _execute(op)
        assert value["overall_status"] == "COMPLIANT"
        assert value["dataset_location"].endswith("good.parquet")
        assert value["schema_version"] and value["run_id"]
        assert ti.pushed == []   # the return value is Airflow's XCom push

    def test_breach_under_fail_pushes_the_result_then_fails_the_task(
        self, airflow: Any, orders: dict[str, Path],
    ) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=str(orders["contract"]), location=str(orders["bad"]), on_breach="fail",
        )
        ti = _FakeTaskInstance()
        with pytest.raises(_FakeAirflowError, match=r'Contract "orders" breached.*quality\.min_value\(amount\)') as info:
            op.execute({"ti": ti})
        assert isinstance(info.value.__cause__, DataContractBreachError)
        [(key, value)] = ti.pushed
        assert key == "return_value"
        assert value["overall_status"] == "BREACH"

    def test_breach_follows_the_contract_gate_by_default(self, airflow: Any, orders: dict[str, Path]) -> None:
        # the contract's on_breach defaults to warn: the task succeeds
        op = airflow.AkadValidateOperator(task_id="v", contract_path=orders["contract"], location=str(orders["bad"]))
        value, _ = _execute(op)
        assert value["overall_status"] == "BREACH"
        assert value["clause_counts"]["FAIL"] == 1

    def test_warn_clauses_never_fail_the_task(self, airflow: Any, orders: dict[str, Path]) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["warn_contract"], location=str(orders["bad"]), on_breach="fail",
        )
        value, _ = _execute(op)
        assert value["overall_status"] == "COMPLIANT"
        assert value["clause_counts"]["WARN"] == 1

    def test_evaluation_error_under_on_error_fail(self, airflow: Any, orders: dict[str, Path]) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["contract"], location=str(orders["missing"]), on_error="fail",
            redact_values=True,
        )
        ti = _FakeTaskInstance()
        with pytest.raises(_FakeAirflowError, match="could not be evaluated"):
            op.execute({"ti": ti})
        [(_, value)] = ti.pushed
        assert value["overall_status"] == "ERROR"
        assert value["error_message"].endswith("[REDACTED]")

    def test_redaction_covers_the_returned_xcom(self, airflow: Any, orders: dict[str, Path]) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["contract"], location=str(orders["bad"]), redact_values=True,
        )
        value, _ = _execute(op)
        assert "98765" not in str(value)
        op.redact_values = False
        value, _ = _execute(op)
        assert "98765" in str(value)

    def test_classified_redaction_of_the_xcom(self, airflow: Any, tmp_path: Path) -> None:
        data = tmp_path / "people.parquet"
        pq.write_table(pa.table({"email": ["leaked@secret.example"], "amount": [-98765.25]}), data)
        contract = tmp_path / "people.yaml"
        contract.write_text(yaml.safe_dump(_raw(
            location=str(data),
            schema={"columns": [
                {"name": "email", "type": "string", "classification": "pii", "allowed_values": ["a@x.io"]},
                {"name": "amount", "type": "float"},
            ]},
            **_MIN_AMOUNT,
        )), encoding="utf-8")
        op = airflow.AkadValidateOperator(task_id="v", contract_path=contract, redact_values="classified")
        value, _ = _execute(op)
        assert "leaked@secret.example" not in str(value)
        assert "98765" in str(value)

    def test_no_push_when_xcom_push_is_off(self, airflow: Any, orders: dict[str, Path]) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["contract"], location=str(orders["bad"]), on_breach="fail",
            do_xcom_push=False,
        )
        ti = _FakeTaskInstance()
        with pytest.raises(_FakeAirflowError):
            op.execute({"ti": ti})
        assert ti.pushed == []

    def test_options_reach_the_validator(self, airflow: Any, orders: dict[str, Path], tmp_path: Path) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["contract"], periods="", max_keys=3, fail_on_skipped=True,
            failed_rows_dir=tmp_path / "failed", failed_rows_format="csv", retries=2,
        )
        validator = op._validator()
        assert validator.periods is None   # an empty rendered template checks every month
        assert validator.max_keys == 3 and validator.fail_on_skipped is True
        assert validator.failed_rows is not None
        assert validator.contract.dataset.location == "unused"   # no location: the contract's
        assert op.extra == {"retries": 2}   # other arguments go to BaseOperator

    def test_failed_rows_are_written(self, airflow: Any, orders: dict[str, Path], tmp_path: Path) -> None:
        op = airflow.AkadValidateOperator(
            task_id="v", contract_path=orders["contract"], location=str(orders["bad"]),
            failed_rows_dir=tmp_path / "failed",
        )
        value, _ = _execute(op)
        assert (tmp_path / "failed" / value["run_id"] / "manifest.json").is_file()

    def test_airflow_2_imports(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "airflow", _module("airflow"))
        monkeypatch.setitem(sys.modules, "airflow.sdk", None)   # Airflow 2 has no Task SDK
        monkeypatch.setitem(sys.modules, "airflow.models", _module("airflow.models", BaseOperator=_FakeBaseOperator))
        monkeypatch.setitem(
            sys.modules, "airflow.exceptions", _module("airflow.exceptions", AirflowException=_FakeAirflowError),
        )
        module = _fresh_import(monkeypatch, "akad.integrations.airflow")
        assert issubclass(module.AkadValidateOperator, _FakeBaseOperator)
        assert module.AirflowException is _FakeAirflowError

    def test_task_sdk_only_worker_takes_the_sdk_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "airflow", _module("airflow"))
        monkeypatch.setitem(sys.modules, "airflow.sdk", _module("airflow.sdk", BaseOperator=_FakeBaseOperator))
        monkeypatch.setitem(sys.modules, "airflow.exceptions", None)
        monkeypatch.setitem(
            sys.modules, "airflow.sdk.exceptions", _module("airflow.sdk.exceptions", AirflowException=_FakeAirflowError),
        )
        module = _fresh_import(monkeypatch, "akad.integrations.airflow")
        assert module.AirflowException is _FakeAirflowError

    def test_missing_airflow_says_how_to_install_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("airflow", "airflow.sdk", "airflow.models"):
            monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.delitem(sys.modules, "akad.integrations.airflow", raising=False)
        with pytest.raises(ImportError, match=r"AkadValidateOperator.*constraints file") as info:
            importlib.import_module("akad.integrations.airflow")
        assert "no Airflow extra" in str(info.value)


# ─── Dagster ─────────────────────────────────────────────────────────────────

class _Severity(Enum):
    WARN = "WARN"
    ERROR = "ERROR"


class _FakeCheckResult:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def _fake_asset_check(**options: Any) -> Any:
    def decorate(fn: Any) -> Any:
        fn.options = options
        return fn
    return decorate


@pytest.fixture
def dagster(monkeypatch: pytest.MonkeyPatch) -> Any:
    fake = _module(
        "dagster", asset_check=_fake_asset_check, AssetCheckResult=_FakeCheckResult, AssetCheckSeverity=_Severity,
    )
    monkeypatch.setitem(sys.modules, "dagster", fake)
    return _fresh_import(monkeypatch, "akad.integrations.dagster")


class TestDagsterAssetCheck:
    def test_definition(self, dagster: Any, orders: dict[str, Path]) -> None:
        check = dagster.akad_asset_check("orders", orders["contract"], blocking=True)
        assert check.options == {
            "asset": "orders", "name": "akad_contract", "blocking": True,
            "description": 'Akad data contract "orders" 1.0.0',
        }
        named = dagster.akad_asset_check("orders", orders["contract"], name="c2", description="mine")
        assert named.options["name"] == "c2" and named.options["description"] == "mine"

    def test_compliant_run_passes_with_metadata(self, dagster: Any, orders: dict[str, Path]) -> None:
        check = dagster.akad_asset_check("orders", orders["contract"], location=str(orders["good"]))
        outcome = check(context=None)
        assert outcome.passed is True
        md = outcome.metadata
        assert md["contract"] == "orders" and md["contract_version"] == "1.0.0"
        assert md["status"] == "COMPLIANT" and md["row_count"] == 2
        assert md["clauses_pass"] >= 1 and md["clauses_fail"] == 0
        assert isinstance(md["run_id"], str) and isinstance(md["duration_ms"], float)
        assert "clauses_not_passed" not in md
        assert all(value is not None for value in md.values())

    def test_breach_severity_follows_the_gate(self, dagster: Any, orders: dict[str, Path]) -> None:
        warn = dagster.akad_asset_check("orders", orders["contract"], location=str(orders["bad"]))(None)
        assert (warn.passed, warn.severity) == (False, _Severity.WARN)   # contract on_breach: warn
        assert warn.metadata["clauses_not_passed"] == "FAIL quality.min_value(amount)"
        fail = dagster.akad_asset_check(
            "orders", orders["contract"], location=str(orders["bad"]), on_breach="fail",
        )(None)
        assert (fail.passed, fail.severity) == (False, _Severity.ERROR)

    def test_warn_clauses_map_to_warn_severity(self, dagster: Any, orders: dict[str, Path]) -> None:
        outcome = dagster.akad_asset_check(
            "orders", orders["warn_contract"], location=str(orders["bad"]), on_breach="fail",
        )(None)
        assert (outcome.passed, outcome.severity) == (False, _Severity.WARN)
        assert outcome.metadata["clauses_warn"] == 1

    def test_evaluation_error(self, dagster: Any, orders: dict[str, Path]) -> None:
        outcome = dagster.akad_asset_check(
            "orders", orders["contract"], location=str(orders["missing"]), on_error="fail", redact_values=True,
        )(None)
        assert (outcome.passed, outcome.severity) == (False, _Severity.ERROR)
        assert outcome.metadata["status"] == "ERROR"
        assert outcome.metadata["error_message"].endswith("[REDACTED]")

    def test_loaded_contract_and_argument_checks(self, dagster: Any, orders: dict[str, Path]) -> None:
        from akad import load_contract

        contract = load_contract(orders["contract"])
        outcome = dagster.akad_asset_check("orders", contract=contract, location=str(orders["good"]))(None)
        assert outcome.passed is True
        with pytest.raises(ValueError, match="either contract_path or contract"):
            dagster.akad_asset_check("orders")
        with pytest.raises(ValueError, match="either contract_path or contract"):
            dagster.akad_asset_check("orders", orders["contract"], contract=contract)

    @pytest.mark.parametrize(
        ("status", "clauses", "on_breach", "on_error", "expected"),
        [
            (OverallStatus.COMPLIANT, [], "fail", "fail", (True, "ERROR")),
            (OverallStatus.COMPLIANT, [ClauseStatus.WARN], "fail", "fail", (False, "WARN")),
            (OverallStatus.BREACH, [ClauseStatus.FAIL], "warn", "warn", (False, "WARN")),
            (OverallStatus.BREACH, [ClauseStatus.FAIL], "fail", "warn", (False, "ERROR")),
            (OverallStatus.ERROR, [ClauseStatus.ERROR], "fail", "warn", (False, "WARN")),
            (OverallStatus.ERROR, [ClauseStatus.ERROR], "warn", "fail", (False, "ERROR")),
            # a breach with an errored clause: either gate set to fail blocks
            (OverallStatus.BREACH, [ClauseStatus.FAIL, ClauseStatus.ERROR], "warn", "fail", (False, "ERROR")),
        ],
    )
    def test_check_outcome(
        self, dagster: Any, status: OverallStatus, clauses: list[ClauseStatus], on_breach: str, on_error: str,
        expected: tuple[bool, str],
    ) -> None:
        result = make_validation_result(
            status=status, clauses=[ClauseResult("t", f"c{i}", s, {}, {}, "") for i, s in enumerate(clauses)],
        )
        assert dagster.check_outcome(result, on_breach=on_breach, on_error=on_error) == expected

    def test_long_clause_lists_are_cut(self, dagster: Any) -> None:
        clauses = [ClauseResult("business_rule", f"r{i}", ClauseStatus.FAIL, {}, {}, "") for i in range(25)]
        md = dagster.check_metadata(make_validation_result(status=OverallStatus.BREACH, clauses=clauses))
        lines = md["clauses_not_passed"].splitlines()
        assert len(lines) == 21 and lines[-1] == "and 5 more"

    def test_missing_dagster_says_how_to_install_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "dagster", None)
        monkeypatch.delitem(sys.modules, "akad.integrations.dagster", raising=False)
        with pytest.raises(ImportError, match=r"akad_asset_check.*no Dagster extra.*pip install dagster"):
            importlib.import_module("akad.integrations.dagster")


# ─── OpenLineage ─────────────────────────────────────────────────────────────

# The DataQualityAssertionsDatasetFacet spec, version 1-0-1 (without the
# InputDatasetFacet base, whose _producer/_schemaURL are checked below).
_FACET_SCHEMA = {
    "type": "object",
    "required": ["_producer", "_schemaURL", "assertions"],
    "properties": {
        "_producer": {"type": "string", "format": "uri"},
        "_schemaURL": {"type": "string", "format": "uri"},
        "assertions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "assertion": {"type": "string"},
                    "success": {"type": "boolean"},
                    "column": {"type": "string"},
                },
                "required": ["assertion", "success"],
                "additionalProperties": False,
            },
        },
    },
}


def _mixed_result() -> Any:
    return make_validation_result(status=OverallStatus.BREACH, clauses=[
        ClauseResult("schema.column_nullable", "id", ClauseStatus.PASS, {}, {}, ""),
        ClauseResult("quality.min_value", "amount", ClauseStatus.FAIL, {}, {}, "min -5 below 0"),
        ClauseResult("quality.null_percentage", "note", ClauseStatus.WARN, {}, {}, ""),
        ClauseResult("business_rule", "positive_total", ClauseStatus.ERROR, {}, {}, ""),
        ClauseResult("volume.min_rows", None, ClauseStatus.PASS, {}, {}, ""),
        ClauseResult("volume.max_drop_percentage", None, ClauseStatus.SKIPPED, {}, {}, ""),
        ClauseResult("aggregate_rule", "unique_ids", ClauseStatus.PASS, {}, {}, ""),
    ])


_EXPECTED_ASSERTIONS = [
    {"assertion": "schema.column_nullable", "success": True, "column": "id"},
    {"assertion": "quality.min_value", "success": False, "column": "amount"},
    {"assertion": "quality.null_percentage", "success": False, "column": "note"},
    {"assertion": "business_rule(positive_total)", "success": False},
    {"assertion": "volume.min_rows", "success": True},
    {"assertion": "aggregate_rule(unique_ids)", "success": True},
]


class TestOpenLineage:
    def test_facet_dict_follows_the_spec(self) -> None:
        from akad import __version__
        from akad.integrations import openlineage

        facet = openlineage.to_openlineage_facet(_mixed_result())
        jsonschema.validate(facet, _FACET_SCHEMA)
        assert facet["assertions"] == _EXPECTED_ASSERTIONS
        assert facet["_schemaURL"].startswith("https://openlineage.io/spec/facets/1-0-1/DataQualityAssertionsDatasetFacet.json")
        assert facet["_producer"].endswith(f"/v{__version__}")
        assert openlineage.FACET_KEY == "dataQualityAssertions"
        assert openlineage.to_openlineage_facet(_mixed_result(), producer="me")["_producer"] == "me"

    def test_facet_from_a_real_run_carries_no_data(self) -> None:
        from akad import DataContract, validate_dataframe
        from akad.integrations.openlineage import to_openlineage_facet

        contract = DataContract.model_validate(_raw(**_MIN_AMOUNT))
        facet = to_openlineage_facet(validate_dataframe(pd.DataFrame({"amount": [-98765.25]}), contract))
        jsonschema.validate(facet, _FACET_SCHEMA)
        assert "98765" not in str(facet)
        assert {"assertion": "quality.min_value", "success": False, "column": "amount"} in facet["assertions"]

    def test_client_facet_object_with_a_fake_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from akad.integrations.openlineage import to_openlineage_facet_object

        class Assertion:
            def __init__(self, assertion: str, success: bool, column: str | None = None) -> None:
                self.entry = {"assertion": assertion, "success": success, "column": column}

        class DataQualityAssertionsDatasetFacet:
            def __init__(self, assertions: list[Assertion]) -> None:
                self.assertions = assertions

        name = "openlineage.client.generated.data_quality_assertions_dataset"
        monkeypatch.setitem(sys.modules, name, _module(
            name, Assertion=Assertion, DataQualityAssertionsDatasetFacet=DataQualityAssertionsDatasetFacet,
        ))
        facet = to_openlineage_facet_object(_mixed_result())
        assert isinstance(facet, DataQualityAssertionsDatasetFacet)
        assert [a.entry for a in facet.assertions] == [{"column": None, **e} for e in _EXPECTED_ASSERTIONS]

    def test_client_facet_object_with_the_real_client(self) -> None:
        pytest.importorskip("openlineage.client.generated.data_quality_assertions_dataset")
        import json

        from openlineage.client.serde import Serde

        from akad.integrations.openlineage import to_openlineage_facet_object

        data = json.loads(Serde.to_json(to_openlineage_facet_object(_mixed_result())))
        assert "DataQualityAssertionsDatasetFacet.json" in data["_schemaURL"]
        # newer clients add empty optional fields (params): compare the spec's three
        got = [{k: v for k, v in a.items() if k in ("assertion", "success", "column")} for a in data["assertions"]]
        assert got == _EXPECTED_ASSERTIONS

    def test_missing_client_says_how_to_install_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from akad.integrations.openlineage import to_openlineage_facet_object

        monkeypatch.setitem(sys.modules, "openlineage.client.generated.data_quality_assertions_dataset", None)
        with pytest.raises(ImportError, match=r'pip install "akad-framework\[openlineage\]"'):
            to_openlineage_facet_object(_mixed_result())


# ─── OpenTelemetry ───────────────────────────────────────────────────────────

@pytest.fixture
def spans() -> Any:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return types.SimpleNamespace(tracer=provider.get_tracer("test"), finished=exporter.get_finished_spans)


class TestOpenTelemetry:
    def test_one_span_per_run_with_an_event_per_clause(self, spans: Any, orders: dict[str, Path]) -> None:
        from opentelemetry.trace import StatusCode

        from akad.integrations.otel import traced_validate

        contract = DataContractValidator(contract_path=orders["contract"]).contract
        frame = pd.DataFrame({"amount": [1.0, -98765.25]})
        result = traced_validate(contract, frame, tracer=spans.tracer)
        [span] = spans.finished()
        assert span.name == "akad.validate"
        attrs = dict(span.attributes)
        assert attrs["akad.run_id"] == result.run_id
        assert attrs["akad.contract"] == "orders" and attrs["akad.contract_version"] == "1.0.0"
        assert attrs["akad.status"] == "BREACH" and attrs["akad.row_count"] == 2
        assert attrs["akad.duration_ms"] == result.duration_ms
        assert attrs["akad.clauses.fail"] == 1 and attrs["akad.clauses.warn"] == 0
        events = [dict(e.attributes) for e in span.events if e.name == "akad.clause"]
        assert len(events) == len(result.clause_results)
        assert {"akad.clause.type": "quality.min_value", "akad.clause.target": "amount",
                "akad.clause.status": "FAIL"} in events
        assert span.status.status_code == StatusCode.ERROR
        assert "98765" not in str(attrs) + str(events)

    def test_compliant_run_from_storage(self, spans: Any, orders: dict[str, Path]) -> None:
        from opentelemetry.trace import StatusCode

        from akad import load_contract
        from akad.integrations._common import with_location
        from akad.integrations.otel import traced_validate

        contract = with_location(load_contract(orders["contract"]), str(orders["good"]))
        validator = DataContractValidator(contract=contract)
        traced_validate(validator, tracer=spans.tracer, clause_events=False)
        [span] = spans.finished()
        assert span.attributes["akad.status"] == "COMPLIANT"
        assert span.events == () or list(span.events) == []
        assert span.status.status_code == StatusCode.UNSET

    def test_span_is_a_child_of_the_current_span(self, spans: Any, orders: dict[str, Path]) -> None:
        from akad.integrations.otel import traced_validate

        with spans.tracer.start_as_current_span("task") as parent:
            traced_validate(str(orders["contract"]), pd.DataFrame({"amount": [1.0]}), tracer=spans.tracer)
        child = next(s for s in spans.finished() if s.name == "akad.validate")
        assert child.parent is not None
        assert child.parent.span_id == parent.get_span_context().span_id

    def test_gate_exception_is_recorded_and_propagates(self, spans: Any, orders: dict[str, Path]) -> None:
        from opentelemetry.trace import StatusCode

        from akad.integrations.otel import traced_validate

        with pytest.raises(DataContractBreachError):
            traced_validate(
                orders["contract"], pd.DataFrame({"amount": [-1.0]}), tracer=spans.tracer, on_breach="fail",
            )
        [span] = spans.finished()
        assert span.attributes["akad.status"] == "BREACH"
        assert span.status.status_code == StatusCode.ERROR
        assert any(e.name == "exception" for e in span.events)

    def test_rule_id_is_an_event_attribute(self, spans: Any) -> None:
        from akad.integrations.otel import record_result

        result = make_validation_result(clauses=[
            ClauseResult("row_rule", "r", ClauseStatus.PASS, {}, {}, "", rule_id="R-1"),
        ])
        with spans.tracer.start_as_current_span("mine") as span:
            record_result(span, result)
        [done] = spans.finished()
        [event] = done.events
        assert dict(event.attributes) == {
            "akad.clause.type": "row_rule", "akad.clause.target": "r",
            "akad.clause.status": "PASS", "akad.clause.rule_id": "R-1",
        }
        assert "akad.duration_ms" not in done.attributes   # None values are left out

    def test_default_tracer_without_an_sdk_is_a_no_op(self, orders: dict[str, Path]) -> None:
        from akad.integrations.otel import get_tracer, traced_validate

        assert get_tracer() is not None
        result = traced_validate(orders["contract"], pd.DataFrame({"amount": [1.0]}))
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_validator_kwargs_need_a_contract(self, orders: dict[str, Path]) -> None:
        from akad.integrations.otel import traced_validate

        validator = DataContractValidator(contract_path=orders["contract"])
        with pytest.raises(TypeError, match="validator_kwargs"):
            traced_validate(validator, pd.DataFrame({"amount": [1.0]}), on_breach="fail")

    def test_missing_api_says_how_to_install_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "opentelemetry.trace", None)
        monkeypatch.delitem(sys.modules, "akad.integrations.otel", raising=False)
        with pytest.raises(ImportError, match=r'pip install "akad-framework\[otel\]"'):
            importlib.import_module("akad.integrations.otel")
