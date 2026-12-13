"""The trace matrix (akad.trace and `akad trace`): clause -> rule -> status."""
from __future__ import annotations

import yaml
from typer.testing import CliRunner

from akad.cli import app
from akad.models.contract import DataContract
from akad.trace import COLUMNS, NO_SOURCE, to_csv, to_markdown, trace_rows

runner = CliRunner()

HEADER = "clause,doc,ref,status,rule,rule_type,severity,effective_from,effective_to,on_fail"


def contract_dict() -> dict:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "trace", "version": "1.0.0", "owner": {"team": "t", "email": "e@example.com"}},
        "dataset": {"format": "parquet", "location": "data/snapshot/"},
        "business_rules": [{
            "name": "RI-05", "expression": "not (dpd > 90) or impaired_flag",
            "source": {"doc": "bnm2022", "ref": "PD 032-13", "clause": "FR-2", "status": "VERIFIED"},
        }],
        "aggregate_rules": [{
            "name": "RI-24", "dataset": "snapshot", "unique": ["facility_id", "period"],
            "severity": "soft", "effective_from": "2023-01-01", "effective_to": "2025-12-31",
            "source": [
                {"doc": "bnm2022", "clause": "FR-3", "status": "SECONDARY"},
                {"doc": "ifrs9", "ref": "MFRS 9", "clause": "FR-1", "status": "UNVERIFIED-NUM"},
            ],
        }],
        "temporal_rules": [{"name": "RI-45", "kind": "max_run", "cond": "moratorium_flag", "max": 6}],
    }


def contract() -> DataContract:
    return DataContract.model_validate(contract_dict())


class TestTraceRows:
    def test_one_row_per_clause_and_one_for_a_missing_source(self):
        rows = trace_rows(contract())
        assert len(rows) == 4

    def test_every_row_has_every_column(self):
        for row in trace_rows(contract()):
            assert list(row) == list(COLUMNS)

    def test_rule_without_source_is_flagged_and_sorts_last(self):
        rows = trace_rows(contract())
        assert rows[-1]["status"] == NO_SOURCE == "NO-SOURCE"
        assert rows[-1]["rule"] == "RI-45"
        assert rows[-1]["clause"] == ""
        assert all(r["status"] != NO_SOURCE for r in rows[:-1])

    def test_rule_types(self):
        by_rule = {r["rule"]: r["rule_type"] for r in trace_rows(contract())}
        assert by_rule == {"RI-05": "business", "RI-24": "aggregate", "RI-45": "temporal"}

    def test_sorted_by_clause(self):
        rows = trace_rows(contract())
        assert [(r["clause"], r["rule"]) for r in rows] == [
            ("FR-1", "RI-24"), ("FR-2", "RI-05"), ("FR-3", "RI-24"), ("", "RI-45"),
        ]

    def test_same_clause_is_sorted_by_rule(self):
        raw = contract_dict()
        shared = {"doc": "d", "clause": "C-1", "status": "VERIFIED"}
        raw["business_rules"] = [
            {"name": "b", "expression": "a > 1", "source": shared},
            {"name": "a", "expression": "a > 1", "source": shared},
        ]
        raw["aggregate_rules"] = []
        raw["temporal_rules"] = []
        rows = trace_rows(DataContract.model_validate(raw))
        assert [r["rule"] for r in rows] == ["a", "b"]

    def test_row_values(self):
        first = trace_rows(contract())[0]
        assert first == {
            "clause": "FR-1", "doc": "ifrs9", "ref": "MFRS 9", "status": "UNVERIFIED-NUM",
            "rule": "RI-24", "rule_type": "aggregate", "severity": "soft",
            "effective_from": "2023-01-01", "effective_to": "2025-12-31", "on_fail": "fail",
        }

    def test_business_rule_defaults(self):
        row = next(r for r in trace_rows(contract()) if r["rule"] == "RI-05")
        assert row["severity"] == "hard"
        assert row["effective_from"] == ""
        assert row["effective_to"] == ""
        assert row["on_fail"] == "fail"

    def test_clause_missing_inside_a_source(self):
        raw = contract_dict()
        raw["temporal_rules"][0]["source"] = {"doc": "d", "status": "INFERRED"}
        row = next(r for r in trace_rows(DataContract.model_validate(raw)) if r["rule"] == "RI-45")
        assert row["clause"] == ""
        assert row["status"] == "INFERRED"
        assert row["ref"] == ""

    def test_contract_without_rules(self):
        raw = contract_dict()
        for section in ("business_rules", "aggregate_rules", "temporal_rules"):
            raw.pop(section)
        assert trace_rows(DataContract.model_validate(raw)) == []


class TestFormats:
    def test_csv_header(self):
        text = to_csv(trace_rows(contract()))
        assert text.splitlines()[0] == HEADER

    def test_csv_has_one_line_per_row(self):
        rows = trace_rows(contract())
        assert len(to_csv(rows).splitlines()) == len(rows) + 1

    def test_csv_of_no_rows_is_just_the_header(self):
        assert to_csv([]) == HEADER + "\n"

    def test_markdown_header_separator_and_rows(self):
        rows = trace_rows(contract())
        lines = to_markdown(rows).splitlines()
        assert len(lines) == len(rows) + 2
        assert lines[0] == "| " + " | ".join(COLUMNS) + " |"
        assert set(lines[1]) <= set("|-")
        assert lines[1].count("---") == len(COLUMNS)
        assert lines[2].startswith("| FR-1 | ifrs9 |")

    def test_markdown_escapes_pipes(self):
        rows = [{**trace_rows(contract())[0], "ref": "a|b"}]
        assert "a\\|b" in to_markdown(rows)


class TestCli:
    def _write(self, tmp_path):
        path = tmp_path / "contract.yaml"
        path.write_text(yaml.safe_dump(contract_dict()), encoding="utf-8")
        return path

    def test_csv_on_stdout(self, tmp_path):
        result = runner.invoke(app, ["trace", "-c", str(self._write(tmp_path))])
        assert result.exit_code == 0
        lines = result.stdout.splitlines()
        assert lines[0] == HEADER
        assert len(lines) == 5
        assert lines[-1].startswith(",,,NO-SOURCE,RI-45,temporal,hard")

    def test_markdown(self, tmp_path):
        result = runner.invoke(app, ["trace", "-c", str(self._write(tmp_path)), "--format", "md"])
        assert result.exit_code == 0
        lines = result.stdout.splitlines()
        assert lines[0].startswith("| clause | doc |")
        assert lines[1].startswith("|---|")
        assert len(lines) == 6

    def test_unknown_format(self, tmp_path):
        result = runner.invoke(app, ["trace", "-c", str(self._write(tmp_path)), "--format", "xml"])
        assert result.exit_code == 2

    def test_output_file(self, tmp_path):
        out = tmp_path / "out.csv"
        result = runner.invoke(app, ["trace", "-c", str(self._write(tmp_path)), "-o", str(out)])
        assert result.exit_code == 0
        assert "Wrote 4 trace line(s)" in result.stdout
        assert out.read_text(encoding="utf-8").splitlines()[0] == HEADER
        assert HEADER not in result.stdout

    def test_missing_contract(self, tmp_path):
        result = runner.invoke(app, ["trace", "-c", str(tmp_path / "missing.yaml")])
        assert result.exit_code == 2

    def test_invalid_contract(self, tmp_path):
        path = tmp_path / "bad.yaml"
        path.write_text("apiVersion: nope\n", encoding="utf-8")
        result = runner.invoke(app, ["trace", "-c", str(path)])
        assert result.exit_code == 2
