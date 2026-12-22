"""Tests for the akad CLI — check, validate, infer, diff, trace."""
from __future__ import annotations

import json
import re

import yaml
from typer.testing import CliRunner

from akad.cli import app
from akad.models.contract import DataContract

runner = CliRunner()


def _write_contract_yaml(tmp_path, location, *, min_rows=1, on_breach="warn"):
    path = tmp_path / "contract.yaml"
    path.write_text(f"""\
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: cli_sales
  version: "1.0.0"
  owner:
    team: Test Team
    email: test@example.com
dataset:
  format: parquet
  location: {location}
on_breach: {on_breach}
volume:
  min_rows: {min_rows}
""")
    return path


class TestCheck:
    def test_valid_contract_exits_zero(self, tmp_path):
        path = _write_contract_yaml(tmp_path, "/tmp/whatever.parquet")
        result = runner.invoke(app, ["check", "--contract", str(path)])
        assert result.exit_code == 0
        assert "OK" in result.output
        assert "cli_sales v1.0.0" in result.output

    # Exit 2 for an invalid or missing contract since #53 (was 1), as in validate and diff.
    def test_invalid_yaml_exits_two(self, tmp_path):
        path = tmp_path / "broken.yaml"
        path.write_text("apiVersion: wrong/version\nkind: Nope\n")
        result = runner.invoke(app, ["check", "--contract", str(path)])
        assert result.exit_code == 2
        assert result.stderr.startswith("Error: ")

    def test_missing_file_exits_two(self, tmp_path):
        result = runner.invoke(
            app, ["check", "--contract", str(tmp_path / "missing.yaml")]
        )
        assert result.exit_code == 2
        assert "Error: Contract file not found" in result.stderr


class TestValidate:
    def test_compliant_exits_zero(self, tmp_path, tmp_parquet):
        path = _write_contract_yaml(tmp_path, tmp_parquet.as_posix())
        result = runner.invoke(app, ["validate", "--contract", str(path)])
        assert result.exit_code == 0
        assert "COMPLIANT" in result.output

    def test_breach_warn_mode_exits_one(self, tmp_path, tmp_parquet):
        path = _write_contract_yaml(tmp_path, tmp_parquet.as_posix(), min_rows=999)
        result = runner.invoke(app, ["validate", "--contract", str(path)])
        assert result.exit_code == 1
        assert "BREACH" in result.output
        assert "Failed clauses" in result.output

    def test_breach_fail_mode_exits_one(self, tmp_path, tmp_parquet):
        """on_breach: fail raises internally — CLI still prints result, exit 1."""
        path = _write_contract_yaml(tmp_path, tmp_parquet.as_posix(),
                                    min_rows=999, on_breach="fail")
        result = runner.invoke(app, ["validate", "--contract", str(path)])
        assert result.exit_code == 1
        assert "BREACH" in result.output

    def test_json_output(self, tmp_path, tmp_parquet):
        path = _write_contract_yaml(tmp_path, tmp_parquet.as_posix(), min_rows=999)
        result = runner.invoke(
            app, ["validate", "--contract", str(path), "--output", "json"]
        )
        payload = json.loads(result.output)
        # Since #52 the JSON is exactly ValidationResult.to_dict(): every clause,
        # with the status in each clause instead of failed_/errored_clauses lists.
        assert payload["schema_version"] == "1.2"
        assert payload["overall_status"] == "BREACH"
        assert payload["row_count"] == 10
        failed = [c for c in payload["clause_results"] if c["status"] == "FAIL"]
        assert failed[0]["clause_type"] == "volume.min_rows"

    def test_unreadable_dataset_warn_mode_exits_two(self, tmp_path):
        path = _write_contract_yaml(tmp_path, (tmp_path / "missing.parquet").as_posix())
        result = runner.invoke(app, ["validate", "--contract", str(path)])
        assert result.exit_code == 2
        assert "ERROR" in result.output
        assert "Failed to read dataset" in result.output

    def test_unreadable_dataset_fail_mode_exits_two(self, tmp_path):
        path = _write_contract_yaml(tmp_path, (tmp_path / "missing.parquet").as_posix(),
                                    on_breach="fail")
        result = runner.invoke(app, ["validate", "--contract", str(path)])
        assert result.exit_code == 2
        assert "Failed to read dataset" in result.output

    def test_error_json_output_includes_error_message(self, tmp_path):
        path = _write_contract_yaml(tmp_path, (tmp_path / "missing.parquet").as_posix())
        result = runner.invoke(
            app, ["validate", "--contract", str(path), "--output", "json"]
        )
        payload = json.loads(result.output)
        assert result.exit_code == 2
        assert payload["overall_status"] == "ERROR"
        assert "Failed to read dataset" in payload["error_message"]
        assert payload["clause_results"] == []

    def test_unloadable_contract_exits_two(self, tmp_path):
        result = runner.invoke(
            app, ["validate", "--contract", str(tmp_path / "missing.yaml")]
        )
        assert result.exit_code == 2


class TestInfer:
    def test_infers_contract_to_stdout(self, tmp_parquet):
        result = runner.invoke(app, [
            "infer", "--name", "transactions", "--location", str(tmp_parquet),
        ])
        assert result.exit_code == 0
        # strip the leading `#` comment header before parsing as YAML
        body = "\n".join(
            line for line in result.output.splitlines() if not line.startswith("#")
        )
        contract = DataContract.model_validate(yaml.safe_load(body))
        assert contract.metadata.name == "transactions"
        assert contract.dataset.location == str(tmp_parquet)
        assert {c.name for c in contract.schema_.columns} == {
            "transaction_id", "amount", "currency_code", "status",
        }

    def test_infers_contract_to_output_file(self, tmp_path, tmp_parquet):
        out = tmp_path / "starter.yaml"
        result = runner.invoke(app, [
            "infer", "--name", "transactions", "--location", str(tmp_parquet),
            "--output", str(out),
        ])
        assert result.exit_code == 0
        assert "Wrote starter contract" in result.output
        assert out.exists()
        body = "\n".join(
            line for line in out.read_text().splitlines() if not line.startswith("#")
        )
        contract = DataContract.model_validate(yaml.safe_load(body))
        assert contract.metadata.name == "transactions"

    def test_requires_location_for_parquet(self):
        result = runner.invoke(app, ["infer", "--name", "x"])
        assert result.exit_code == 2
        assert "--location is required" in result.output

    def test_requires_connection_string_and_table_for_sql(self):
        result = runner.invoke(app, ["infer", "--name", "x", "--format", "sql"])
        assert result.exit_code == 2
        assert "--connection-string and --table-name are required" in result.output

    def test_rejects_unsupported_format(self):
        result = runner.invoke(app, ["infer", "--name", "x", "--format", "csv"])
        assert result.exit_code == 2
        # Typer may render the error in a coloured box that wraps the line.
        plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
        plain = " ".join(re.sub(r"[\u2500-\u257f]", " ", plain).split())
        assert "'csv' is not one of 'parquet', 'sql'" in plain


def _write_volume_contract(tmp_path, filename, *, min_rows):
    path = tmp_path / filename
    path.write_text(f"""\
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: cli_sales
  version: "1.0.0"
  owner:
    team: Test Team
    email: test@example.com
dataset:
  format: parquet
  location: /tmp/x.parquet
on_breach: warn
volume:
  min_rows: {min_rows}
""")
    return path


class TestDiff:
    def test_no_breaking_changes_exits_zero(self, tmp_path):
        old = _write_volume_contract(tmp_path, "old.yaml", min_rows=500)
        new = _write_volume_contract(tmp_path, "new.yaml", min_rows=1000)  # tightened
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(new)])
        assert result.exit_code == 0
        assert "NON_BREAKING" in result.output

    def test_breaking_change_exits_one(self, tmp_path):
        old = _write_volume_contract(tmp_path, "old.yaml", min_rows=1000)
        new = _write_volume_contract(tmp_path, "new.yaml", min_rows=500)  # loosened
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(new)])
        assert result.exit_code == 1
        assert "BREAKING" in result.output
        assert "breaking" in result.output  # summary line

    def test_no_differences_message(self, tmp_path):
        old = _write_volume_contract(tmp_path, "old.yaml", min_rows=500)
        new = _write_volume_contract(tmp_path, "new.yaml", min_rows=500)
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(new)])
        assert result.exit_code == 0
        assert "No differences detected" in result.output

    def test_json_output(self, tmp_path):
        old = _write_volume_contract(tmp_path, "old.yaml", min_rows=1000)
        new = _write_volume_contract(tmp_path, "new.yaml", min_rows=500)
        result = runner.invoke(app, [
            "diff", "--old", str(old), "--new", str(new), "--output", "json",
        ])
        payload = json.loads(result.output)
        assert payload[0]["severity"] == "BREAKING"
        assert payload[0]["path"] == "volume.min_rows"

    def test_requires_old_and_new_args(self):
        result = runner.invoke(app, ["diff"])
        assert result.exit_code == 2

    def test_unloadable_old_contract_exits_two(self, tmp_path):
        new = _write_volume_contract(tmp_path, "new.yaml", min_rows=500)
        result = runner.invoke(app, [
            "diff", "--old", str(tmp_path / "missing.yaml"), "--new", str(new),
        ])
        assert result.exit_code == 2
