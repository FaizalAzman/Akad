"""Issue #54: unknown keys are errors by default, a published contract JSON
Schema, readable load errors, an apiVersion dispatch table and a stability
policy page."""
from __future__ import annotations

import json
import re
import textwrap
import warnings
from pathlib import Path

import jsonschema
import pydantic
import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from akad import ContractLoadError, DataContractValidator, load_contract
from akad.cli import app
from akad.contract_errors import find_unknown_keys, format_validation_error
from akad.contract_loader import API_VERSIONS, SUPPORTED_API_VERSIONS
from akad.models.contract import DataContract, UnknownContractKeyWarning
from akad.schema import (
    SCHEMA_ID,
    contract_json_schema,
    load_contract_schema,
    schema_paths,
    schema_text,
)

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "website" / "content" / "docs"

HEAD = """\
apiVersion: datacontract/v1
kind: DataContract
metadata: {name: c, version: "1.0.0", owner: {team: t, email: e}}
dataset: {format: parquet, location: x.parquet}
"""


def _write(tmp_path: Path, text: str, name: str = "contract.yaml") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def _load_error(path: Path, **kwargs) -> str:
    with pytest.raises(ContractLoadError) as info:
        load_contract(path, **kwargs)
    assert info.value.path == str(path)
    return str(info.value)


# ─── 1. Unknown keys ──────────────────────────────────────────────────────────

class TestUnknownKeysAreErrors:
    def test_top_level_typo_is_an_error_by_default(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n")
        message = _load_error(path)
        assert f"{path}: freshnes: unknown key; did you mean 'freshness'?" in message
        assert "strict=False" in message  # says how to opt out

    def test_nested_typo_gives_the_key_path(self, tmp_path):
        path = _write(tmp_path, HEAD + "schema:\n  columns:\n    - {name: a, type: string}\n"
                                       "    - {name: b, type: string, nulable: false}\n")
        assert f"{path}: schema.columns[1].nulable: unknown key; did you mean 'nullable'?" in _load_error(path)

    def test_every_unknown_key_is_reported_at_once(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n"
                                       "quality: [{column: a, max_null_percentag: 0}]\n")
        message = _load_error(path)
        assert "freshnes: unknown key" in message
        assert "quality[0].max_null_percentag: unknown key" in message

    def test_no_close_match_lists_the_expected_keys(self, tmp_path):
        path = _write(tmp_path, HEAD + "zzz: 1\n")
        assert "zzz: unknown key; expected one of: aggregate_rules, apiVersion," in _load_error(path)

    def test_unknown_keys_are_listed_with_other_errors(self, tmp_path):
        # The typo is why max_age_hours is missing: both are shown.
        path = _write(tmp_path, HEAD + "freshness: {max_age_hour: 24}\n")
        message = _load_error(path)
        assert "freshness.max_age_hour: unknown key; did you mean 'max_age_hours'?" in message
        assert "freshness.max_age_hours: required key is missing" in message

    def test_strict_false_warns_once_per_key_with_paths(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n"
                                       "schema: {columns: [{name: a, type: string, nulable: false}]}\n")
        with pytest.warns(UnknownContractKeyWarning) as record:
            contract = load_contract(path, strict=False)
        assert contract.freshness is None
        messages = [str(w.message) for w in record]
        assert messages == [
            f"{path}: freshnes: unknown key is ignored, so any rule it declares is not enforced; "
            "did you mean 'freshness'?",
            f"{path}: schema.columns[0].nulable: unknown key is ignored, so any rule it declares is "
            "not enforced; did you mean 'nullable'?",
        ]

    def test_strict_false_warning_points_at_the_caller(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n")
        with pytest.warns(UnknownContractKeyWarning) as record:
            load_contract(path, strict=False)
        assert record[0].filename == __file__

    def test_validator_is_strict_by_default(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n")
        with pytest.raises(ContractLoadError, match="freshnes: unknown key"):
            DataContractValidator(contract_path=path)

    def test_validator_strict_false_warning_points_at_the_caller(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n")
        with pytest.warns(UnknownContractKeyWarning, match="freshnes") as record:
            DataContractValidator(contract_path=path, strict=False)
        assert record[0].filename == __file__

    def test_model_validate_still_warns_and_points_at_the_caller(self):
        raw = yaml.safe_load(HEAD + "schema: {columns: [{name: a, type: string, nulable: false}]}\n")
        with pytest.warns(UnknownContractKeyWarning, match=r"ColumnSpec: unknown key\(s\) \['nulable'\]") as record:
            DataContract.model_validate(raw)
        assert record[0].filename == __file__

    def test_legacy_null_keys_are_not_errors(self, tmp_path):
        path = _write(tmp_path, HEAD.replace("location: x.parquet}", "location: x.parquet, catalog_uri: null}"))
        with warnings.catch_warnings():
            warnings.simplefilter("error", UnknownContractKeyWarning)
            load_contract(path)

    def test_bare_on_key_is_not_unknown(self):
        # YAML 1.1 reads `on:` as true; join keys use `on`.
        rule = yaml.safe_load("{name: r, dataset: snapshot, on: [id]}")
        from akad.models.contract import LookupSpec
        assert True in rule
        assert find_unknown_keys(LookupSpec, rule) == []

    def test_examples_and_fixtures_load_strictly(self):
        paths = [*sorted((ROOT / "contracts").glob("*.yaml")), *sorted((ROOT / "tests" / "fixtures").rglob("*.yaml"))]
        assert len(paths) >= 3
        for path in paths:
            with warnings.catch_warnings():
                warnings.simplefilter("error", UnknownContractKeyWarning)
                load_contract(path)

    def test_docs_contracts_load_strictly(self, tmp_path):
        files = [ROOT / "README.md", *sorted(DOCS.glob("*.mdx"))]
        checked = 0
        for doc in files:
            for i, block in enumerate(re.findall(r"```ya?ml[^\n]*\n(.*?)```", doc.read_text(encoding="utf-8"), re.S)):
                data = yaml.safe_load(block)
                if isinstance(data, dict) and "apiVersion" in data:
                    path = tmp_path / f"{doc.stem}-{i}.yaml"
                    path.write_text(block, encoding="utf-8")
                    load_contract(path)
                    checked += 1
        assert checked >= 3


class TestCli:
    runner = CliRunner()

    def test_check_fails_on_unknown_keys_without_a_flag(self, tmp_path):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n")
        result = self.runner.invoke(app, ["check", "--contract", str(path)])
        assert result.exit_code == 2
        assert f"Error: {path}: freshnes: unknown key; did you mean 'freshness'?" in result.stderr
        assert "--no-strict" in result.stderr  # says how to opt out

    @pytest.mark.parametrize("command", ["diff", "trace"])
    def test_other_commands_fail_on_unknown_keys_without_a_flag(self, tmp_path, command):
        path = _write(tmp_path, HEAD + "freshnes: {max_age_hours: 24}\n")
        args = ["diff", "--old", str(path), "--new", str(path)] if command == "diff" else ["trace", "-c", str(path)]
        result = self.runner.invoke(app, args)
        assert result.exit_code == 2
        assert "freshnes: unknown key" in result.stderr

    def test_no_strict_warning_names_the_file_and_key_path(self, tmp_path):
        path = _write(tmp_path, HEAD + "schema: {columns: [{name: a, type: string, nulable: false}]}\n")
        result = self.runner.invoke(app, ["check", "--contract", str(path), "--no-strict"])
        assert result.exit_code == 0
        assert (f"Warning: {path}: schema.columns[0].nulable: unknown key is ignored, so any rule it "
                "declares is not enforced; did you mean 'nullable'?") in result.stderr

    def test_check_reports_readable_errors(self, tmp_path):
        path = _write(tmp_path, HEAD + "schema: {columns: [{name: a, type: strng}]}\n")
        result = self.runner.invoke(app, ["check", "--contract", str(path)])
        assert result.exit_code == 2
        assert "schema.columns[0].type: expected one of string, integer," in result.stderr
        assert "pydantic" not in result.output


class TestSchemaCommand:
    runner = CliRunner()

    def test_prints_the_schema(self):
        result = self.runner.invoke(app, ["schema"])
        assert result.exit_code == 0
        assert result.stdout == schema_text()
        assert json.loads(result.stdout)["$id"] == SCHEMA_ID

    def test_writes_a_file(self, tmp_path):
        out = tmp_path / "datacontract-v1.json"
        result = self.runner.invoke(app, ["schema", "-o", str(out)])
        assert result.exit_code == 0
        assert json.loads(out.read_text(encoding="utf-8")) == contract_json_schema()
        assert str(out) in result.stdout

    def test_unwritable_output_exits_2_without_traceback(self, tmp_path):
        result = self.runner.invoke(app, ["schema", "--output", str(tmp_path / "missing-dir" / "s.json")])
        assert result.exit_code == 2
        assert result.stderr.startswith("Error: cannot write ")
        assert "Traceback" not in result.output


# ─── 2. JSON Schema ───────────────────────────────────────────────────────────

# The committed schema is written with the pydantic in uv.lock. Older pydantic
# versions render a few details differently (CI's lowest-direct job installs
# 2.4.2), so the exact comparison runs only on this version and newer ones.
_SCHEMA_PYDANTIC = (2, 13)


def _pydantic_version() -> tuple[int, int]:
    major, minor = pydantic.VERSION.split(".")[:2]
    return int(major), int(minor)


def _yaml_12(value):
    """PyYAML reads YAML 1.1, where a bare `on:` key is true; editors read
    YAML 1.2, where it is the string "on". Undo it, and turn dates into
    strings, before checking against the schema."""
    if isinstance(value, dict):
        return {("on" if k is True else str(k)): _yaml_12(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_yaml_12(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


class TestJsonSchema:
    @pytest.mark.parametrize("path", schema_paths(), ids=["package", "repo"])
    def test_committed_schema_is_not_stale(self, path):
        assert path.is_file(), f"{path} is missing: run `uv run python -m akad.schema`"
        if _pydantic_version() < _SCHEMA_PYDANTIC:
            pytest.skip(f"pydantic {pydantic.VERSION} renders the schema differently from the locked version")
        committed = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        assert committed == schema_text(), f"{path} is stale: run `uv run python -m akad.schema`"

    def test_output_is_deterministic(self):
        text = schema_text()
        assert text == schema_text()
        assert json.loads(text) == contract_json_schema()
        assert text == json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    def test_schema_is_valid_and_packaged(self):
        schema = load_contract_schema()
        jsonschema.Draft202012Validator.check_schema(schema)
        assert schema["$id"] == SCHEMA_ID
        assert SCHEMA_ID.endswith("/main/schemas/datacontract-v1.json")
        assert "apiVersion" in schema["properties"]
        assert "schema" in schema["properties"]  # YAML spelling, not schema_

    def test_example_contracts_validate_against_the_schema(self):
        validator = jsonschema.Draft202012Validator(contract_json_schema())
        for path in sorted((ROOT / "contracts").glob("*.yaml")):
            data = _yaml_12(yaml.safe_load(path.read_text(encoding="utf-8")))
            errors = [f"{list(e.absolute_path)}: {e.message}" for e in validator.iter_errors(data)]
            assert errors == [], f"{path.name}: {errors}"

    def test_schema_rejects_typos_and_bad_values(self):
        validator = jsonschema.Draft202012Validator(contract_json_schema())
        base = _yaml_12(yaml.safe_load(HEAD))
        assert list(validator.iter_errors(base)) == []
        assert list(validator.iter_errors({**base, "freshnes": {"max_age_hours": 1}}))
        assert list(validator.iter_errors({**base, "schema": {"columns": [{"name": "a", "type": "strng"}]}}))

    def test_example_contracts_reference_the_schema(self):
        line = f"# yaml-language-server: $schema={SCHEMA_ID}"
        for path in sorted((ROOT / "contracts").glob("*.yaml")):
            assert path.read_text(encoding="utf-8").splitlines()[0] == line
        assert line in (DOCS / "contract-reference.mdx").read_text(encoding="utf-8")


# ─── 3. Readable load errors ──────────────────────────────────────────────────

class TestLoadErrors:
    def test_no_regex_dump_and_no_pydantic_links(self, tmp_path):
        path = _write(tmp_path, HEAD.replace('version: "1.0.0"', 'version: "1.0"'))
        message = _load_error(path)
        assert message == (
            f"{path}: metadata.version: expected a semantic version such as 1.0.0 (MAJOR.MINOR.PATCH); got '1.0'"
        )
        assert "errors.pydantic.dev" not in message
        assert "^(0|" not in message

    def test_enum_lists_the_allowed_values(self, tmp_path):
        path = _write(tmp_path, HEAD + "schema:\n  columns:\n    - {name: a, type: string}\n"
                                       "    - {name: b, type: integer}\n    - {name: c, type: strng}\n")
        assert _load_error(path) == (
            f"{path}: schema.columns[2].type: expected one of string, integer, long, float, boolean, "
            "date, timestamp, decimal, array, struct; got 'strng'"
        )

    def test_one_line_per_problem(self, tmp_path):
        path = _write(tmp_path, HEAD + "on_breach: maybe\nquality: [{column: a, max_null_percentage: abc}]\n")
        assert _load_error(path).splitlines() == [
            f"{path}: on_breach: expected one of warn, fail; got 'maybe'",
            f"{path}: quality[0].max_null_percentage: expected a number; got 'abc'",
        ]

    def test_missing_section_and_wrong_shape(self, tmp_path):
        path = _write(tmp_path, "apiVersion: datacontract/v1\nkind: DataContract\nmetadata:\n"
                                "dataset: {format: parquet}\nquality: {column: a}\n")
        assert _load_error(path).splitlines() == [
            f"{path}: metadata: expected a mapping (key: value pairs); got an empty value",
            f"{path}: quality: expected a list; got a mapping",
        ]

    def test_union_is_one_line(self, tmp_path):
        path = _write(tmp_path, HEAD + "schema: {columns: [{name: a, type: string, allowed_values: [{x: 1}]}]}\n")
        assert _load_error(path) == (
            f"{path}: schema.columns[0].allowed_values[0]: expected a string, an integer, a number or a boolean; "
            "got a mapping"
        )

    def test_model_check_message_is_kept(self, tmp_path):
        path = _write(tmp_path, HEAD.replace("format: parquet", "format: parqet"))
        assert _load_error(path) == (
            f"{path}: dataset.format: Unsupported dataset format 'parqet'; registered formats: iceberg, parquet, sql"
        )

    def test_missing_api_version_says_what_to_write(self, tmp_path):
        path = _write(tmp_path, HEAD.replace("apiVersion: datacontract/v1\n", ""))
        assert _load_error(path) == f"{path}: apiVersion: required key is missing; use apiVersion: datacontract/v1"

    def test_empty_file(self, tmp_path):
        path = _write(tmp_path, "# nothing yet\n")
        assert _load_error(path) == (
            f"{path}: the file is empty; a contract is a YAML mapping with at least "
            "apiVersion, kind, metadata and dataset"
        )

    @pytest.mark.parametrize(("text", "kind"), [("- a\n- b\n", "a list"), ("just text\n", "a string")])
    def test_top_level_not_a_mapping(self, tmp_path, text, kind):
        path = _write(tmp_path, text)
        assert _load_error(path).startswith(f"{path}: the top level is {kind}; a contract must be a YAML mapping")

    def test_yaml_syntax_error_gives_line_and_column(self, tmp_path):
        path = _write(tmp_path, "apiVersion: datacontract/v1\nkind: DataContract\nmetadata:\n  name: x\n   version: 1\n")
        with pytest.raises(ContractLoadError) as info:
            load_contract(path)
        assert str(info.value) == f"{path}: line 5, column 11: not valid YAML: mapping values are not allowed here"
        assert isinstance(info.value.__cause__, yaml.YAMLError)

    def test_unclosed_quote_names_where_it_started(self, tmp_path):
        path = _write(tmp_path, 'apiVersion: datacontract/v1\nkind: "DataContract\nmetadata: x\n')
        assert _load_error(path) == (
            f"{path}: line 4, column 1: not valid YAML: found unexpected end of stream "
            "(while scanning a quoted scalar at line 2, column 7)"
        )

    def test_validation_error_is_the_cause(self, tmp_path):
        path = _write(tmp_path, HEAD + "on_breach: maybe\n")
        with pytest.raises(ContractLoadError) as info:
            load_contract(path)
        assert isinstance(info.value.__cause__, ValidationError)

    def test_formatter_handles_a_whole_contract_error(self):
        raw = yaml.safe_load(HEAD + "datasets: {snapshot: {format: parquet, location: y}}\n")
        with pytest.raises(ValidationError) as info:
            DataContract.model_validate(raw)
        assert format_validation_error(info.value) == ["datasets: 'snapshot' is the name of the primary dataset"]


# ─── 4. apiVersion dispatch ───────────────────────────────────────────────────

class TestApiVersion:
    def test_table_has_v1(self):
        assert {"datacontract/v1": DataContract} == API_VERSIONS
        assert SUPPORTED_API_VERSIONS == ("datacontract/v1",)

    def test_unsupported_version_lists_the_supported_ones(self, tmp_path):
        path = _write(tmp_path, HEAD.replace("datacontract/v1", "datacontract/v2"))
        assert _load_error(path) == (
            f"{path}: apiVersion: 'datacontract/v2' is not supported by this version of Akad; "
            "supported: datacontract/v1"
        )

    def test_non_string_version(self, tmp_path):
        path = _write(tmp_path, HEAD.replace("datacontract/v1", "1"))
        assert "apiVersion: 1 is not supported" in _load_error(path)


# ─── 5. Stability policy ──────────────────────────────────────────────────────

class TestStabilityPolicy:
    def test_page_exists_and_is_registered(self):
        page = (DOCS / "stability.mdx").read_text(encoding="utf-8")
        assert "DeprecationWarning" in page
        assert "at least one minor release" in page
        assert "stability" in json.loads((DOCS / "meta.json").read_text(encoding="utf-8"))["pages"]
