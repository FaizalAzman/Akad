"""Issue #53: the CLI checks option values, has --version, one exit-code table
(0 ok, 1 breach / breaking change, 2 invalid input or could not evaluate),
gate flags on validate, logging configured once, no stream changes at import,
and CSV cells that cannot run as spreadsheet formulas."""
from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
import yaml
from typer.testing import CliRunner

import akad
import akad.cli as cli
from akad.cli import app
from akad.trace import COLUMNS, to_csv

runner = CliRunner()


def _contract(tmp_path: Path, location: str, *, extra: str = "", name: str = "contract.yaml") -> Path:
    path = tmp_path / name
    path.write_text(
        "apiVersion: datacontract/v1\n"
        "kind: DataContract\n"
        "metadata:\n"
        "  name: cli53\n"
        '  version: "1.0.0"\n'
        "  owner: {team: t, email: t@example.com}\n"
        "dataset:\n"
        "  format: parquet\n"
        f"  location: {location}\n"
        "on_breach: warn\n" + extra,
        encoding="utf-8",
    )
    return path


BREACH = "volume:\n  min_rows: 999\n"
ERRORED = "business_rules:\n  - name: needs_missing\n    expression: \"no_such_column > 0\"\n"


# ─── option values ────────────────────────────────────────────────────────────

class TestChoices:
    @pytest.mark.parametrize("args", [
        ["validate", "-c", "x.yaml", "-o", "xml"],
        ["diff", "--old", "a.yaml", "--new", "b.yaml", "-o", "xml"],
        ["trace", "-c", "x.yaml", "-f", "xml"],
        ["infer", "--name", "x", "-f", "csv"],
        ["validate", "-c", "x.yaml", "--on-breach", "maybe"],
        ["validate", "-c", "x.yaml", "--on-error", "maybe"],
        ["--log-level", "loud", "check", "-c", "x.yaml"],
    ])
    def test_bad_value_exits_two_with_usage_error(self, args):
        result = runner.invoke(app, args)
        assert result.exit_code == 2
        assert "Invalid value" in result.output

    def test_log_level_is_case_insensitive(self, tmp_path):
        path = _contract(tmp_path, "x.parquet")
        result = runner.invoke(app, ["--log-level", "INFO", "check", "-c", str(path)])
        assert result.exit_code == 0


class TestVersion:
    def test_prints_version(self):
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert result.stdout == f"akad {akad.__version__}\n"


# ─── exit codes ───────────────────────────────────────────────────────────────

class TestExitCodes:
    def test_check_invalid_contract_exits_two_without_traceback(self, tmp_path):
        path = tmp_path / "bad.yaml"
        path.write_text("apiVersion: datacontract/v1\nkind: DataContract\n", encoding="utf-8")
        result = runner.invoke(app, ["check", "-c", str(path)])
        assert result.exit_code == 2
        assert result.stderr.startswith("Error: Contract")
        assert "Traceback" not in result.output
        assert isinstance(result.exception, SystemExit)

    def test_infer_unreadable_dataset_exits_two(self, tmp_path):
        result = runner.invoke(app, ["infer", "--name", "x", "--location", str(tmp_path / "missing.parquet")])
        assert result.exit_code == 2
        assert result.stderr.startswith("Error: ")
        assert isinstance(result.exception, SystemExit)

    def test_infer_unwritable_output_exits_two(self, tmp_parquet, tmp_path):
        result = runner.invoke(app, [
            "infer", "--name", "x", "--location", str(tmp_parquet), "-o", str(tmp_path),  # a directory
        ])
        assert result.exit_code == 2
        assert result.stderr.startswith(f"Error: cannot write {tmp_path}")

    def test_trace_unwritable_output_exits_two(self, tmp_path):
        path = _contract(tmp_path, "x.parquet")
        result = runner.invoke(app, ["trace", "-c", str(path), "-o", str(tmp_path)])
        assert result.exit_code == 2
        assert result.stderr.startswith("Error: cannot write")

    def test_diff_invalid_new_contract_exits_two(self, tmp_path):
        old = _contract(tmp_path, "x.parquet", name="old.yaml")
        bad = tmp_path / "new.yaml"
        bad.write_text("not: [valid", encoding="utf-8")
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(bad)])
        assert result.exit_code == 2
        assert "is not valid YAML" in result.stderr

    def test_diff_json_and_exit_one_on_breaking(self, tmp_path):
        old = _contract(tmp_path, "x.parquet", extra="volume:\n  min_rows: 10\n", name="old.yaml")
        new = _contract(tmp_path, "x.parquet", extra="volume:\n  min_rows: 5\n", name="new.yaml")
        result = runner.invoke(app, ["diff", "--old", str(old), "--new", str(new), "-o", "json"])
        assert result.exit_code == 1
        assert '"severity": "BREAKING"' in result.stdout

    def test_validate_breach_with_errored_clause_still_exits_one(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra=BREACH + ERRORED)
        result = runner.invoke(app, ["validate", "-c", str(path)])
        assert result.exit_code == 1
        assert "Errored clauses:" in result.stdout


# ─── validate flags ───────────────────────────────────────────────────────────

class TestValidateFlags:
    def test_on_breach_warn_exits_zero(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra=BREACH)
        result = runner.invoke(app, ["validate", "-c", str(path), "--on-breach", "warn"])
        assert result.exit_code == 0
        assert "BREACH" in result.stdout

    def test_on_breach_fail_exits_one(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra=BREACH)
        result = runner.invoke(app, ["validate", "-c", str(path), "--on-breach", "fail"])
        assert result.exit_code == 1
        assert "BREACH" in result.stdout

    def test_on_error_warn_exits_zero(self, tmp_path):
        path = _contract(tmp_path, (tmp_path / "missing.parquet").as_posix())
        result = runner.invoke(app, ["validate", "-c", str(path), "--on-error", "warn"])
        assert result.exit_code == 0
        assert "ERROR" in result.stdout

    def test_on_error_fail_exits_two(self, tmp_path):
        path = _contract(tmp_path, (tmp_path / "missing.parquet").as_posix())
        result = runner.invoke(app, ["validate", "-c", str(path), "--on-error", "fail"])
        assert result.exit_code == 2

    def test_on_breach_warn_leaves_errored_clauses_exiting_two(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra=BREACH + ERRORED)
        result = runner.invoke(app, ["validate", "-c", str(path), "--on-breach", "warn"])
        assert result.exit_code == 2

    def test_both_warn_exits_zero(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra=BREACH + ERRORED)
        result = runner.invoke(app, ["validate", "-c", str(path), "--on-breach", "warn", "--on-error", "warn"])
        assert result.exit_code == 0

    def test_fail_on_skipped(self, tmp_path):
        data = tmp_path / "empty.parquet"
        pd.DataFrame({"amount": pd.Series([], dtype="float64")}).to_parquet(data)
        path = _contract(tmp_path, data.as_posix(), extra="business_rules:\n  - name: positive\n    expression: \"amount > 0\"\n")
        assert runner.invoke(app, ["validate", "-c", str(path)]).exit_code == 0
        result = runner.invoke(app, ["validate", "-c", str(path), "--fail-on-skipped"])
        assert result.exit_code == 1
        assert "BREACH" in result.stdout

    def test_strict_rejects_unknown_keys(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra="freshnes: {}\n")
        result = runner.invoke(app, ["validate", "-c", str(path), "--strict"])
        assert result.exit_code == 2
        assert result.stderr.startswith("Error: ")
        assert "freshnes" in result.stderr

    def test_no_strict_warns_on_unknown_keys(self, tmp_path, tmp_parquet):
        path = _contract(tmp_path, tmp_parquet.as_posix(), extra="freshnes: {}\n")
        result = runner.invoke(app, ["validate", "-c", str(path), "--no-strict"])
        assert result.exit_code == 0
        assert "Warning: " in result.stderr
        assert "freshnes" in result.stderr

    @pytest.mark.parametrize("command", ["diff", "trace"])
    def test_strict_on_other_commands(self, tmp_path, command):
        path = _contract(tmp_path, "x.parquet", extra="freshnes: {}\n")
        args = ["diff", "--old", str(path), "--new", str(path)] if command == "diff" else ["trace", "-c", str(path)]
        assert runner.invoke(app, [*args, "--strict"]).exit_code == 2
        result = runner.invoke(app, [*args, "--no-strict"])
        assert result.exit_code == 0
        assert "Warning: " in result.stderr


# ─── logging ──────────────────────────────────────────────────────────────────

class TestLogging:
    def test_run_error_is_printed_once_by_default(self, tmp_path):
        path = _contract(tmp_path, (tmp_path / "missing.parquet").as_posix())
        result = runner.invoke(app, ["validate", "-c", str(path)])
        assert result.exit_code == 2
        assert result.output.count("Failed to read dataset") == 1
        assert "Validation error" not in result.stderr

    def test_info_level_shows_run_line_and_engine_error(self, tmp_path):
        path = _contract(tmp_path, (tmp_path / "missing.parquet").as_posix())
        result = runner.invoke(app, ["--log-level", "info", "validate", "-c", str(path)])
        assert result.exit_code == 2
        assert "ERROR akad.engine: Validation error run_id=" in result.stderr
        assert "INFO akad.sdk: Validation run_id=" in result.stderr

    def test_logging_configured_once(self, tmp_path):
        path = _contract(tmp_path, "x.parquet")
        for _ in range(3):
            runner.invoke(app, ["check", "-c", str(path)])
        handlers = [h for h in akad_logger().handlers if h.get_name() == "akad-cli"]
        assert len(handlers) == 1


def akad_logger():
    import logging

    return logging.getLogger("akad")


# ─── streams ──────────────────────────────────────────────────────────────────

class TestStreams:
    def test_import_does_not_reconfigure_streams(self):
        code = (
            "import io, sys\n"
            "sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')\n"
            "import akad.cli\n"
            "print(sys.stdout.encoding, file=sys.__stderr__)\n"
        )
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        )
        assert done.stderr.strip() == "cp1252"

    def test_cli_entry_makes_output_utf8(self, tmp_path):
        old = _contract(tmp_path, "x.parquet", extra="volume:\n  min_rows: 5\n", name="old.yaml")
        new = _contract(tmp_path, "x.parquet", extra="volume:\n  min_rows: 10\n", name="new.yaml")
        env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "akad.cli", "diff", "--old", str(old), "--new", str(new)],
            capture_output=True, env=env, check=False,
        )
        assert done.returncode == 0, done.stderr
        assert "✓ NON_BREAKING" in done.stdout.decode("utf-8")

    def test_use_utf8_output(self, monkeypatch):
        fake_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        fake_err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        monkeypatch.setattr(sys, "stdout", fake_out)
        monkeypatch.setattr(sys, "stderr", fake_err)
        cli._use_utf8_output()
        assert (fake_out.encoding, fake_err.encoding) == ("utf-8", "utf-8")


# ─── trace CSV ────────────────────────────────────────────────────────────────

class TestTraceCsvEscaping:
    @pytest.mark.parametrize("value", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
    def test_formula_cells_get_a_quote(self, value):
        row = dict.fromkeys(COLUMNS, "")
        row["doc"] = value
        body = to_csv([row]).split("\n", 1)[1]
        assert body.startswith(f",'{value}") or body.startswith(f",\"'{value}")

    def test_plain_cells_unchanged(self):
        row = {**dict.fromkeys(COLUMNS, ""), "doc": "bnm2022", "effective_from": "2024-01-01", "ref": "a=b"}
        assert to_csv([row]).splitlines()[1] == ",bnm2022,a=b,,,,,2024-01-01,"

    def test_cli_escapes_contract_text(self, tmp_path):
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump({
            "apiVersion": "datacontract/v1",
            "kind": "DataContract",
            "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "e@example.com"}},
            "dataset": {"format": "parquet", "location": "x.parquet"},
            "business_rules": [{
                "name": "R1", "expression": "amount > 0",
                "source": {"doc": '=HYPERLINK("http://example.com","x")', "clause": "@cmd", "ref": "-2", "status": "VERIFIED"},
            }],
        }), encoding="utf-8")
        result = runner.invoke(app, ["trace", "-c", str(path)])
        assert result.exit_code == 0
        line = result.stdout.splitlines()[1]
        assert line.startswith("'@cmd,")
        assert "'=HYPERLINK(" in line
        assert ",'-2," in line
