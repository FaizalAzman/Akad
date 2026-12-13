"""Issue #62: column classification (pii / confidential / public) and the
redaction modes all, classified and none.

The leakage tests run one contract through every channel that carries data
values out of the process (result JSON, HTML / Markdown / JUnit reports, log
records, DataContractError.result, the callback's result, CLI output and
files) in each mode, and check that the classified secrets never appear under
``all`` and ``classified``, and that unclassified values still do under
``classified``.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import jsonschema
import pandas as pd
import pytest
import yaml
from typer.testing import CliRunner

from akad import DataContractValidator, load_contract
from akad.cli import app
from akad.differ import DiffSeverity, diff_contracts
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.profiler import generate_contract, profile_dataframe
from akad.report import to_html, to_junit_xml, to_markdown
from akad.result_schema import load_result_schema
from akad.schema import contract_json_schema
from akad.sdk import DataContractBreachError, DataContractEvaluationError
from akad.secrets import (
    REDACTED,
    clause_columns,
    is_sensitive_column,
    parse_redact_mode,
    redact_result,
    redaction_mode,
    redaction_scope,
    sensitive_columns,
    should_mask_column,
    should_redact,
)

runner = CliRunner()

SECRET_EMAIL = "secret.person@example.com"
SECRET_SALARY_MIN = "-999.25"
SECRET_SALARY_MAX = "123456.75"
SECRET_CALLBACK = "CALLBACK-SECRET-9"
SECRET_PATH = "SECRET-PATH-62"
CLASSIFIED_SECRETS = (SECRET_EMAIL, SECRET_SALARY_MIN, SECRET_SALARY_MAX)

# Values of unclassified columns: kept under `classified`.
PLAIN_STATUS = "WEIRD_STATUS"
PLAIN_AMOUNT = "-5.5"
PLAIN_ORDER = "ORD-1"

MODES = ("all", "classified", "none")


@pytest.fixture(autouse=True)
def _no_env_redaction(monkeypatch):
    monkeypatch.delenv("AKAD_REDACT_VALUES", raising=False)


def _frame() -> pd.DataFrame:
    return pd.DataFrame({
        "order_id": ["ORD-1", "ORD-2", "ORD-3"],
        "email": [SECRET_EMAIL, "b@corp.com", "c@corp.com"],
        "salary": [-999.25, 123456.75, 100.0],
        "status": ["OPEN", PLAIN_STATUS, "OPEN"],
        "amount": [-5.5, 10.0, 20.0],
    })


def _contract_dict(location: str = "data.parquet", on_breach: str = "warn") -> dict:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "people", "version": "1.0.0", "owner": {"team": "t", "email": "o@example.com"}},
        "dataset": {"format": "parquet", "location": location},
        "on_breach": on_breach,
        "schema": {"columns": [
            {"name": "order_id", "type": "string"},
            {"name": "email", "type": "string", "classification": "pii",
             "allowed_values": ["b@corp.com", "c@corp.com"]},
            {"name": "salary", "type": "float", "classification": "confidential"},
            {"name": "status", "type": "string", "allowed_values": ["OPEN", "CLOSED"]},
            {"name": "amount", "type": "float", "classification": "public"},
        ]},
        "quality": [
            {"column": "salary", "min_value": 0},              # FAIL, observed min is secret
            {"column": "salary", "max_value": 1e9},            # PASS, observed max is secret
            {"column": "amount", "min_value": 0},              # FAIL, plain
        ],
        "business_rules": [
            {"name": "amount_positive_by_email", "expression": "amount > 0", "key": ["email"]},
            {"name": "salary_positive", "expression": "salary > 0", "key": ["order_id"]},
            {"name": "amount_positive", "expression": "amount > 0", "key": ["order_id"]},
        ],
        "row_rules": [
            {"name": "email_domain", "expect": "email in ['b@corp.com', 'c@corp.com']", "key": ["order_id"]},
            {"name": "amount_by_email", "expect": "amount > 0", "key": ["email"]},
            {"name": "amount_row", "expect": "amount > 0", "key": ["order_id"]},
        ],
    }


def _contract(**kwargs) -> DataContract:
    return DataContract.model_validate(_contract_dict(**kwargs))


class _Raising:
    """A custom validator whose exception quotes a value: Akad cannot tell
    which column it came from."""

    def validate(self, _df, _contract, _reader_last_modified):
        raise ValueError(f"cannot parse {SECRET_EMAIL}")


def _validator(mode, **kwargs) -> DataContractValidator:
    return DataContractValidator(contract=_contract(), redact_values=mode, **kwargs)


def _raw():
    return DataContractValidator(contract=_contract(), extra_validators=[_Raising()]).validate_dataframe(_frame())


def _by_target(result_dict: dict) -> dict:
    return {(c["clause_type"], c["clause_target"]): c for c in result_dict["clause_results"]}


def _all_text(result, contract) -> str:
    """Every rendering of *result*: JSON, HTML, Markdown and JUnit."""
    return "\n".join([
        json.dumps(result.to_dict()),
        to_html(result, contract),
        to_markdown(result, contract),
        to_junit_xml(result),
    ])


def _assert_clean(text: str, secrets=CLASSIFIED_SECRETS) -> None:
    for secret in secrets:
        assert secret not in text, f"{secret!r} leaked"


# ─── Contract model and JSON Schema ──────────────────────────────────────────

class TestModel:
    def test_classification_is_read(self):
        columns = {c.name: c.classification for c in _contract().schema_.columns}
        assert columns == {
            "order_id": None, "email": "pii", "salary": "confidential", "status": None, "amount": "public",
        }

    def test_unknown_level_is_refused(self):
        data = _contract_dict()
        data["schema"]["columns"][0]["classification"] = "secret"
        with pytest.raises(ValueError, match="classification"):
            DataContract.model_validate(data)

    def test_misspelt_key_is_still_refused_by_the_loader(self, tmp_path):
        data = _contract_dict()
        data["schema"]["columns"][0]["clasification"] = "pii"
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        with pytest.raises(Exception, match="clasification"):
            load_contract(path)

    def test_unset_classification_is_not_dumped(self):
        dumped = _contract().model_dump(by_alias=True)
        columns = {c["name"]: c for c in dumped["schema"]["columns"]}
        assert "classification" not in columns["order_id"]
        assert columns["email"]["classification"] == "pii"

    def test_json_schema_lists_the_levels(self):
        column = contract_json_schema()["$defs"]["ColumnSpec"]["properties"]["classification"]
        enums = [a.get("enum") for a in column["anyOf"] if "enum" in a]
        assert enums == [["public", "confidential", "pii"]]


# ─── Mode parsing and the old switch ─────────────────────────────────────────

class TestModes:
    @pytest.mark.parametrize(("value", "mode"), [
        (True, "all"), (False, "none"), (None, None),
        ("all", "all"), ("classified", "classified"), ("none", "none"), (" Classified ", "classified"),
        ("1", "all"), ("true", "all"), ("yes", "all"), ("on", "all"),
        ("0", "none"), ("false", "none"), ("no", "none"), ("off", "none"), ("", "none"),
    ])
    def test_parse(self, value, mode):
        assert parse_redact_mode(value) == mode

    def test_parse_refuses_other_values(self):
        with pytest.raises(ValueError, match="all, classified or none"):
            parse_redact_mode("pii")

    @pytest.mark.parametrize(("env", "mode"), [
        ("1", "all"), ("true", "all"), ("yes", "all"), ("classified", "classified"), ("none", "none"),
        ("0", "none"),
        ("typo", "all"),   # fails closed: a typo cannot turn redaction off
    ])
    def test_env_var(self, monkeypatch, env, mode):
        monkeypatch.setenv("AKAD_REDACT_VALUES", env)
        assert redaction_mode() == mode
        assert should_redact() is (mode != "none")

    def test_default_is_none(self):
        assert redaction_mode() == "none"

    def test_scope_accepts_mode_and_switch(self, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        with redaction_scope("classified"):
            assert redaction_mode() == "classified"
        with redaction_scope(False):
            assert redaction_mode() == "none"
        assert redaction_mode() == "all"

    def test_validator_takes_mode_and_switch(self):
        assert _validator(True).redact_mode == "all"
        assert _validator(False).redact_mode == "none"
        assert _validator("classified").redact_mode == "classified"

    def test_validator_refuses_unknown_mode(self):
        with pytest.raises(ValueError, match="all, classified or none"):
            _validator("pii")


# ─── Helpers for code that writes values out (#59) ───────────────────────────

class TestHelpers:
    def test_sensitive_columns(self):
        assert sensitive_columns(_contract()) == {"email", "salary"}
        assert sensitive_columns(None) == frozenset()

    @pytest.mark.parametrize(("name", "sensitive"), [
        ("email", True), ("EMAIL", True), ("customers.email", True), ("salary", True),
        ("amount", False), ("status", False), ("order_id", False),
    ])
    def test_is_sensitive_column(self, name, sensitive):
        assert is_sensitive_column(_contract(), name) is sensitive

    @pytest.mark.parametrize(("mode", "email", "amount"), [
        ("all", True, True), ("classified", True, False), ("none", False, False),
    ])
    def test_should_mask_column(self, mode, email, amount):
        assert should_mask_column(_contract(), "email", mode) is email
        assert should_mask_column(_contract(), "amount", mode) is amount

    def test_should_mask_column_follows_the_mode_in_effect(self):
        with redaction_scope("classified"):
            assert should_mask_column(_contract(), "email")
            assert not should_mask_column(_contract(), "amount")


class TestClauseColumns:
    def _clause(self, clause_type, target, rule_id=None):
        return ClauseResult(clause_type, target, ClauseStatus.FAIL, {}, {}, "", rule_id=rule_id)

    def test_columns_of_each_kind(self):
        c = _contract()
        assert clause_columns(self._clause("schema.allowed_values", "email"), c) == {"email"}
        assert clause_columns(self._clause("quality.min_value", "salary"), c) == {"salary"}
        assert clause_columns(self._clause("schema.no_extra_columns", None), c) == set()
        assert clause_columns(self._clause("business_rule", "amount_positive_by_email"), c) == {"amount", "email"}
        assert clause_columns(self._clause("row_rule", "email_domain", "email_domain"), c) == {"email", "order_id"}

    def test_freshness_volume_periods_and_override(self):
        data = _contract_dict()
        data["periods"] = {"column": "period"}
        data["business_rules"].append({
            "name": "soft", "expression": "amount > 0", "severity": "soft", "override_column": "email",
        })
        c = DataContract.model_validate(data)
        assert clause_columns(self._clause("freshness", "salary"), c) == {"salary"}
        assert clause_columns(self._clause("freshness", None), c) == set()
        assert clause_columns(self._clause("volume.max_drop_percentage", None), c) == {"period"}
        assert clause_columns(self._clause("volume.min_rows", None), _contract()) == set()
        assert clause_columns(self._clause("periods", "customers.email"), c) == {"email"}
        assert "email" in clause_columns(self._clause("business_rule", "soft"), c)

    def test_unknown_columns_are_none(self):
        c = _contract()
        assert clause_columns(self._clause("SchemaValidator", None), c) is None
        assert clause_columns(self._clause("my_custom_check", "amount"), c) is None
        assert clause_columns(self._clause("row_rule", "no_such_rule", "no_such_rule"), c) is None

    def test_default_keys_of_a_sql_rule_count(self):
        # A SQL rule without key reports rows by periods.keys: a classified
        # key column there makes the rule's clause classified.
        data = _contract_dict()
        data["periods"] = {"column": "period", "keys": {"snapshot": ["email"]}}
        data["schema"]["columns"].append({"name": "period", "type": "string"})
        data["row_rules"] = [{"name": "plain", "expect": "amount > 0"}]
        contract = DataContract.model_validate(data)
        clause = self._clause("row_rule", "plain", "plain")
        assert "email" in clause_columns(clause, contract)
        clause.violating_keys = [{"email": SECRET_EMAIL, "period": "2024-01-01"}]
        redacted = redact_result(_raw_with([clause]), mode="classified", contract=contract)
        assert redacted.clause_results[0].violating_keys == [{"email": REDACTED, "period": REDACTED}]


def _raw_with(clauses):
    result = _raw()
    result.clause_results = clauses
    return result


# ─── redact_result in each mode ──────────────────────────────────────────────

class TestRedactResult:
    def test_none_keeps_everything(self):
        raw = _raw()
        assert redact_result(raw, mode="none", contract=_contract()) is raw
        text = _all_text(raw, _contract())
        for secret in (*CLASSIFIED_SECRETS, PLAIN_STATUS, PLAIN_AMOUNT, PLAIN_ORDER):
            assert secret in text

    def test_all_masks_everything(self):
        text = _all_text(redact_result(_raw(), mode="all", contract=_contract()), _contract())
        _assert_clean(text, (*CLASSIFIED_SECRETS, PLAIN_STATUS, PLAIN_AMOUNT, PLAIN_ORDER))

    def test_default_mode_is_all(self):
        raw = _raw()
        assert redact_result(raw).to_dict() == redact_result(raw, mode="all").to_dict()
        assert redact_result(raw, mode=True).to_dict() == redact_result(raw).to_dict()

    def test_classified_without_contract_masks_everything(self):
        raw = _raw()
        assert redact_result(raw, mode="classified").to_dict() == redact_result(raw).to_dict()

    def test_classified_masks_classified_columns_only(self):
        redacted = redact_result(_raw(), mode="classified", contract=_contract())
        text = _all_text(redacted, _contract())
        _assert_clean(text)
        for plain in (PLAIN_STATUS, PLAIN_AMOUNT, PLAIN_ORDER):
            assert plain in text

    def test_classified_clause_by_clause(self):
        clauses = _by_target(redact_result(_raw(), mode="classified", contract=_contract()).to_dict())
        # On a classified column: masked, message rebuilt from the contract.
        assert clauses[("schema.allowed_values", "email")]["observed"] == REDACTED
        assert clauses[("quality.min_value", "salary")]["observed"] == REDACTED
        assert clauses[("quality.max_value", "salary")]["observed"] == {"max": REDACTED}
        # A key column that is classified, and a rule that refers to one.
        assert clauses[("business_rule", "amount_positive_by_email")]["violating_keys"] == [{"email": REDACTED}]
        assert clauses[("business_rule", "salary_positive")]["violating_keys"] == [{"order_id": REDACTED}]
        assert clauses[("row_rule", "email_domain")]["violating_keys"] == [{"order_id": REDACTED}]
        assert clauses[("row_rule", "amount_by_email")]["violating_keys"] == [{"email": REDACTED}]
        # Unclassified (and public) columns keep their values for diagnosis.
        assert clauses[("schema.allowed_values", "status")]["observed"]["unexpected"] == [PLAIN_STATUS]
        assert clauses[("quality.min_value", "amount")]["observed"]["min"] == -5.5
        assert clauses[("business_rule", "amount_positive")]["violating_keys"] == [{"order_id": PLAIN_ORDER}]
        assert clauses[("row_rule", "amount_row")]["violating_keys"] == [{"order_id": PLAIN_ORDER}]
        assert PLAIN_AMOUNT in clauses[("quality.min_value", "amount")]["message"]
        # The custom validator's exception cannot be tied to a column: masked.
        errored = clauses[("_Raising", None)]
        assert errored["status"] == "ERROR"
        assert SECRET_EMAIL not in errored["message"]

    def test_classified_without_classified_columns_masks_nothing(self):
        data = _contract_dict()
        for column in data["schema"]["columns"]:
            column.pop("classification", None)
        contract = DataContract.model_validate(data)
        raw = DataContractValidator(contract=contract, extra_validators=[_Raising()]).validate_dataframe(_frame())
        assert redact_result(raw, mode="classified", contract=contract) is raw

    @pytest.mark.parametrize("mode", MODES)
    def test_redacted_result_matches_the_result_schema(self, mode):
        redacted = redact_result(_raw(), mode=mode, contract=_contract())
        jsonschema.validate(redacted.to_dict(), load_result_schema())


# ─── SDK channels: DataContractError.result, callback, logs ─────────────────

def _records_text(caplog) -> str:
    formatter = logging.Formatter()
    return "\n".join(f"{formatter.format(r)} {r.__dict__!r}" for r in caplog.records)


class TestSdkChannels:
    @pytest.mark.parametrize("mode", MODES)
    def test_breach_error_result_and_callback(self, mode):
        seen = []
        validator = DataContractValidator(
            contract=_contract(on_breach="fail"), redact_values=mode,
            on_breach_callback=lambda _c, r: seen.append(r),
        )
        with pytest.raises(DataContractBreachError) as info:
            validator.validate_dataframe(_frame())
        for result in (info.value.result, seen[0]):
            text = _all_text(result, validator.contract) + str(info.value)
            if mode == "none":
                assert SECRET_EMAIL in text
            else:
                _assert_clean(text)
            if mode == "classified":
                assert PLAIN_STATUS in text and PLAIN_ORDER in text
            if mode == "all":
                assert PLAIN_STATUS not in text

    @pytest.mark.parametrize("mode", MODES)
    def test_callback_exception_is_logged_by_type_only(self, mode, caplog):
        def callback(_contract, _result):
            raise RuntimeError(f"{SECRET_CALLBACK} {SECRET_EMAIL}")

        caplog.set_level(logging.DEBUG, logger="akad")
        _validator(mode, on_breach_callback=callback).validate_dataframe(_frame())
        text = _records_text(caplog)
        assert "RuntimeError" in text
        if mode == "none":
            assert SECRET_CALLBACK in text
        else:
            _assert_clean(text, (SECRET_CALLBACK, *CLASSIFIED_SECRETS))

    @pytest.mark.parametrize("mode", MODES)
    def test_logs_of_a_breach_carry_no_values(self, mode, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        _validator(mode).validate_dataframe(_frame())
        assert caplog.records
        _assert_clean(_records_text(caplog))

    @pytest.mark.parametrize("mode", MODES)
    def test_run_level_error(self, mode, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        location = (tmp_path / SECRET_PATH / "missing.parquet").as_posix()
        validator = DataContractValidator(
            contract=_contract(location=location), redact_values=mode, on_error="fail",
        )
        with pytest.raises(DataContractEvaluationError) as info:
            validator.validate()
        # dataset_location comes from the contract and is never redacted.
        text = _records_text(caplog) + str(info.value) + str(info.value.result.error_message)
        if mode == "none":
            assert SECRET_PATH in text
        else:
            # Under classified the error cannot be tied to a column, and the
            # contract classifies columns: it is masked.
            assert SECRET_PATH not in text
            assert info.value.result.error_message == f"Failed to read dataset: {REDACTED}"

    def test_run_level_error_kept_when_nothing_is_classified(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        data = _contract_dict(location=(tmp_path / SECRET_PATH / "missing.parquet").as_posix())
        for column in data["schema"]["columns"]:
            column.pop("classification", None)
        validator = DataContractValidator(
            contract=DataContract.model_validate(data), redact_values="classified", on_error="fail",
        )
        with pytest.raises(DataContractEvaluationError) as info:
            validator.validate()
        assert SECRET_PATH in info.value.result.error_message
        assert SECRET_PATH in _records_text(caplog)


# ─── akad validate output and files ──────────────────────────────────────────

def _write_case(tmp_path: Path) -> Path:
    data = tmp_path / "data.parquet"
    _frame().to_parquet(data)
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(_contract_dict(data.as_posix())), encoding="utf-8")
    return path


def _cli(tmp_path: Path, *args: str, env: dict | None = None) -> str:
    """Run `akad validate` with a report and a results directory; return the
    output and every file written."""
    contract = _write_case(tmp_path)
    res = runner.invoke(app, [
        "validate", "-c", str(contract), *args,
        "--report", str(tmp_path / "report.html"), "--results-dir", str(tmp_path / "out"),
        "--report-format", "html",
    ], env=env)
    assert res.exit_code == 1, res.output
    md = runner.invoke(app, [
        "validate", "-c", str(contract), *args, "--report", str(tmp_path / "report.md"),
    ], env=env)
    files = [tmp_path / "report.html", tmp_path / "report.md", *(tmp_path / "out").iterdir()]
    return "\n".join([res.output, md.output, *(f.read_text(encoding="utf-8") for f in files)])


class TestCli:
    @pytest.mark.parametrize("output", ["json", "text"])
    def test_classified_mode(self, tmp_path, output):
        text = _cli(tmp_path, "-o", output, "--redact-mode", "classified")
        _assert_clean(text)
        assert PLAIN_STATUS in text and PLAIN_ORDER in text

    @pytest.mark.parametrize("args", [("--redact-mode", "all"), ("--redact",)])
    def test_all_mode(self, tmp_path, args):
        text = _cli(tmp_path, "-o", "json", *args)
        _assert_clean(text, (*CLASSIFIED_SECRETS, PLAIN_STATUS, PLAIN_ORDER))

    @pytest.mark.parametrize("args", [("--redact-mode", "none"), ("--no-redact",), ()])
    def test_none_mode(self, tmp_path, args):
        text = _cli(tmp_path, "-o", "json", *args)
        assert SECRET_EMAIL in text and PLAIN_STATUS in text

    def test_env_var_classified(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "classified")
        text = _cli(tmp_path, "-o", "text")
        _assert_clean(text)
        assert PLAIN_STATUS in text

    def test_flag_overrides_env_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "all")
        text = _cli(tmp_path, "-o", "json", "--redact-mode", "classified")
        _assert_clean(text)
        assert PLAIN_STATUS in text

    def test_contradicting_flags_exit_2(self, tmp_path):
        res = runner.invoke(app, [
            "validate", "-c", str(_write_case(tmp_path)), "--no-redact", "--redact-mode", "classified",
        ])
        assert res.exit_code == 2
        assert "--no-redact means --redact-mode none" in res.output

    def test_agreeing_flags_are_fine(self, tmp_path):
        res = runner.invoke(app, ["validate", "-c", str(_write_case(tmp_path)), "--redact", "--redact-mode", "all"])
        assert res.exit_code == 1
        assert SECRET_EMAIL not in res.output


# ─── akad infer ──────────────────────────────────────────────────────────────

def _sample() -> pd.DataFrame:
    return pd.DataFrame({
        "email": [SECRET_EMAIL, SECRET_EMAIL, "b@corp.com"],
        "salary": [-999.25, 123456.75, 123456.75],
        "status": ["OPEN", "OPEN", "CLOSED"],
        "amount": [1.0, 2.0, 3.0],
    })


class TestInfer:
    def test_classified_columns_get_no_sample_values(self):
        profile = profile_dataframe(
            _sample(), classification={"email": "pii", "salary": "confidential", "status": "public"},
        )
        columns = {c["name"]: c for c in profile["schema"]["columns"]}
        assert columns["email"]["classification"] == "pii"
        assert "allowed_values" not in columns["email"]
        assert columns["status"]["classification"] == "public"
        assert columns["status"]["allowed_values"] == ["CLOSED", "OPEN"]   # public keeps samples
        quality = {q["column"]: q for q in profile["quality"]}
        assert "min_value" not in quality["salary"] and "max_value" not in quality["salary"]
        assert quality["salary"]["max_null_percentage"] == 0.0             # counts stay
        assert quality["amount"]["min_value"] == 1.0
        _assert_clean(json.dumps(profile))

    def test_without_classification_nothing_is_classified(self):
        profile = profile_dataframe(_sample())
        assert all("classification" not in c for c in profile["schema"]["columns"])

    def test_bad_classification(self):
        with pytest.raises(ValueError, match="not one of"):
            profile_dataframe(_sample(), classification={"email": "secret"})
        with pytest.raises(ValueError, match="does not have"):
            profile_dataframe(_sample(), classification={"phone": "pii"})

    def test_generated_contract_is_valid(self):
        contract = generate_contract(
            _sample(), name="n", dataset_format="parquet", owner_team="t", owner_email="e@example.com",
            location="x.parquet", classification={"email": "pii"},
        )
        assert sensitive_columns(contract) == {"email"}

    def test_cli_classify(self, tmp_path):
        data = tmp_path / "d.parquet"
        _sample().to_parquet(data)
        res = runner.invoke(app, [
            "infer", "-n", "n", "--location", str(data), "--classify", "email=pii",
            "--classify", "salary=confidential",
        ])
        assert res.exit_code == 0, res.output
        _assert_clean(res.output)
        doc = yaml.safe_load(res.stdout.split("\n", 3)[3])
        columns = {c["name"]: c for c in doc["schema"]["columns"]}
        assert columns["email"]["classification"] == "pii"

    @pytest.mark.parametrize("item", ["email", "email=secret", "=pii"])
    def test_cli_bad_classify(self, tmp_path, item):
        res = runner.invoke(app, ["infer", "-n", "n", "--location", str(tmp_path / "x.parquet"), "--classify", item])
        assert res.exit_code == 2
        assert "COLUMN=LEVEL" in res.output

    def test_cli_unknown_column(self, tmp_path):
        data = tmp_path / "d.parquet"
        _sample().to_parquet(data)
        res = runner.invoke(app, ["infer", "-n", "n", "--location", str(data), "--classify", "phone=pii"])
        assert res.exit_code == 2
        assert "phone" in res.output


# ─── akad diff ───────────────────────────────────────────────────────────────

def _with_classification(level: str | None) -> DataContract:
    data = _contract_dict()
    column = data["schema"]["columns"][1]
    column.pop("classification")
    if level is not None:
        column["classification"] = level
    return DataContract.model_validate(data)


class TestDiff:
    @pytest.mark.parametrize(("old", "new", "severity"), [
        (None, "pii", DiffSeverity.NON_BREAKING),
        (None, "public", DiffSeverity.NON_BREAKING),
        ("public", "confidential", DiffSeverity.NON_BREAKING),
        ("confidential", "pii", DiffSeverity.NON_BREAKING),
        ("pii", "confidential", DiffSeverity.BREAKING),
        ("pii", "public", DiffSeverity.BREAKING),
        ("confidential", "public", DiffSeverity.BREAKING),
        ("pii", None, DiffSeverity.BREAKING),
        ("public", None, DiffSeverity.BREAKING),
    ])
    def test_classification_change(self, old, new, severity):
        entries = diff_contracts(_with_classification(old), _with_classification(new))
        assert [(e.path, e.severity) for e in entries] == [("schema.columns.email.classification", severity)]

    def test_message(self):
        [entry] = diff_contracts(_with_classification("pii"), _with_classification("public"))
        assert entry.message == "classification changed from 'pii' to 'public': values are handled less strictly"


# ─── Failed-row export (#59) and split() ─────────────────────────────────────

def _export_text(directory: Path) -> tuple[str, list[str]]:
    """Every failed-row file and the manifest as text, and the column names
    of the data files."""
    import pyarrow.parquet as pq

    parts: list[str] = []
    columns: list[str] = []
    for path in sorted(directory.rglob("*")):
        if path.suffix == ".parquet":
            table = pq.read_table(path)
            columns += table.column_names
            parts.append(table.to_pandas().to_csv())
        elif path.is_file():
            if path.suffix == ".csv":
                columns += path.read_text(encoding="utf-8").splitlines()[0].split(",")
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts), columns


def _manifest_of(directory: Path) -> dict:
    [path] = directory.rglob("manifest.json")
    return json.loads(path.read_text(encoding="utf-8"))


class TestFailedRows:
    @pytest.mark.parametrize("fmt", ["parquet", "csv"])
    @pytest.mark.parametrize("mode", MODES)
    def test_export_in_each_mode(self, tmp_path, mode, fmt):
        DataContractValidator(
            contract=_contract(), redact_values=mode, failed_rows_dir=tmp_path, failed_rows_format=fmt,
        ).validate_dataframe(_frame())
        text, columns = _export_text(tmp_path)
        manifest = _manifest_of(tmp_path)
        assert manifest["redaction_mode"] == mode
        assert manifest["redaction"] is (mode != "none")
        if mode == "none":
            assert SECRET_EMAIL in text and PLAIN_STATUS in text
            assert manifest["columns_left_out"] == []
        elif mode == "all":
            _assert_clean(text, (*CLASSIFIED_SECRETS, PLAIN_STATUS, PLAIN_AMOUNT))
            assert manifest["values_included"] is False
        else:
            _assert_clean(text)
            assert "email" not in columns and "salary" not in columns
            assert {"status", "amount", "order_id"} <= set(columns)
            assert PLAIN_STATUS in text
            assert manifest["values_included"] is True
            assert manifest["columns_left_out"] == ["email", "salary"]

    def test_include_values_writes_classified_columns_too(self, tmp_path):
        DataContractValidator(
            contract=_contract(), redact_values="classified", failed_rows_dir=tmp_path,
            failed_rows_include_values=True,
        ).validate_dataframe(_frame())
        text, columns = _export_text(tmp_path)
        assert SECRET_EMAIL in text and "email" in columns
        assert _manifest_of(tmp_path)["columns_left_out"] == []

    def test_arrow_input(self, tmp_path):
        import pyarrow as pa

        DataContractValidator(
            contract=_contract(), redact_values="classified", failed_rows_dir=tmp_path,
        ).validate_dataframe(pa.Table.from_pandas(_frame()))
        text, columns = _export_text(tmp_path)
        _assert_clean(text)
        assert "email" not in columns and PLAIN_STATUS in text

    @pytest.mark.parametrize(("target", "mode", "masked"), [
        ("email", "classified", True), ("status", "classified", False),
        ("status", "all", True), ("email", "none", False),
    ])
    def test_manifest_reason(self, tmp_path, target, mode, masked):
        from akad.failed_rows import FailedRowsOutput, RowCollector, write_failed_rows
        from akad.models.result import OverallStatus, ValidationResult

        result = ValidationResult(
            contract_name="people", contract_version="1.0.0", dataset_location="x", validated_at=_raw().validated_at,
            overall_status=OverallStatus.BREACH, run_id="r1", row_count=1,
            clause_results=[ClauseResult("schema.allowed_values", target, ClauseStatus.FAIL, {}, {}, "")],
        )
        collector = RowCollector()
        collector.start(1, None)
        collector.errors[("schema.allowed_values", target)] = f"cannot compare {SECRET_EMAIL!r}"
        with redaction_scope(mode):
            path = write_failed_rows(_frame().head(1), result, collector, FailedRowsOutput(tmp_path), _contract())
        assert (SECRET_EMAIL in path.read_text(encoding="utf-8")) is not masked

    def test_cli(self, tmp_path):
        out = tmp_path / "failed"
        res = runner.invoke(app, [
            "validate", "-c", str(_write_case(tmp_path)), "--redact-mode", "classified", "--failed-rows", str(out),
        ])
        assert res.exit_code == 1, res.output
        assert "pii and confidential columns left out" in res.output
        text, _ = _export_text(out)
        _assert_clean(text + res.output)
        assert PLAIN_STATUS in text

    @pytest.mark.parametrize("mode", MODES)
    def test_split_returns_the_callers_data_unredacted(self, mode):
        _valid, invalid, result = _validator(mode).split(_frame())
        assert SECRET_EMAIL in set(invalid["email"])
        assert SECRET_EMAIL in json.dumps(result.to_dict())
