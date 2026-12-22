"""Issue #60: evidence reports (HTML, Markdown), JUnit XML and the results
directory, from the SDK and from ``akad validate``.

The Markdown and JUnit golden files are rebuilt with
``AKAD_UPDATE_GOLDEN=1 uv run pytest tests/unit/test_issue_60_reports.py``.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

import akad
from akad import DataContractValidator, load_contract, redact_result
from akad.cli import app
from akad.models.result import ClauseStatus, OverallStatus, ValidationResult
from akad.report import (
    ReportFormat,
    format_for_path,
    result_file_name,
    to_html,
    to_junit_xml,
    to_markdown,
    write_report,
    write_results_dir,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "tests" / "fixtures" / "contracts" / "report_financing.yaml"
GOLDEN = ROOT / "tests" / "fixtures" / "golden"
XSS = "<script>alert('x')</script>"
ATTR_XSS = '"><img src=x onerror=alert(1)>'
runner = CliRunner()


def _frame(product3: str = XSS, id4: str = "C4") -> pd.DataFrame:
    return pd.DataFrame({
        "contract_id": ["C1", "C2", "C3", id4],
        "product": ["murabahah", "ijarah", product3, "ijarah"],
        "profit_rate": [5.0, 18.0, 7.5, 120.0],
        "waived": ["n", "n", "n", "y"],
    })


@pytest.fixture(scope="module")
def contract():
    return load_contract(CONTRACT)


@pytest.fixture(scope="module")
def result(contract) -> ValidationResult:
    return _normalise(DataContractValidator(contract=contract).validate_dataframe(_frame()))


def _normalise(result: ValidationResult) -> ValidationResult:
    """Fix what changes from run to run: run id, time, duration, and the
    dtype name of text columns (``object`` or ``str`` by pandas version)."""
    clauses = [
        replace(c, observed={"dtype": "<text dtype>"}) if c.clause_type == "schema.column_type" else c
        for c in result.clause_results
    ]
    return replace(
        result,
        run_id="0123456789abcdef0123456789abcdef",
        validated_at=dt.datetime(2026, 12, 13, 9, 30, 0, tzinfo=dt.UTC),
        duration_ms=1234.5,
        clause_results=clauses,
    )


def _versionless(text: str) -> str:
    return text.replace(akad.__version__, "X.Y.Z")


def _xml(text: str) -> ET.Element:
    """Parse XML this module generated (not untrusted input)."""
    return ET.fromstring(text.encode("utf-8"))  # noqa: S314


def _check_golden(name: str, text: str) -> None:
    path = GOLDEN / name
    text = _versionless(text)
    if os.environ.get("AKAD_UPDATE_GOLDEN"):
        path.write_text(text, encoding="utf-8", newline="\n")
    assert path.read_text(encoding="utf-8") == text, f"{name} changed; rebuild with AKAD_UPDATE_GOLDEN=1"


# ─── golden files ─────────────────────────────────────────────────────────────

class TestGolden:
    def test_the_fixture_run_covers_every_status(self, result):
        assert {c.status for c in result.clause_results} == set(ClauseStatus)

    def test_markdown(self, result, contract):
        _check_golden("financing_book.report.md", to_markdown(result, contract))

    def test_junit(self, result):
        _check_golden("financing_book.junit.xml", to_junit_xml(result))

    def test_sdk_methods_call_the_module(self, result, contract):
        assert result.to_markdown(contract) == to_markdown(result, contract)
        assert result.to_html(contract) == to_html(result, contract)
        assert result.to_junit_xml() == to_junit_xml(result)
        assert result.to_html() == to_html(result)


# ─── HTML structure ───────────────────────────────────────────────────────────

class _Page(HTMLParser):
    """Every start tag with its attributes, the text per tag, and the doctype."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.doctype = ""
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.stack: list[str] = []
        self.text: dict[str, list[str]] = {}

    def handle_decl(self, decl: str) -> None:
        self.doctype = decl

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag not in {"br", "meta", "img", "link", "input", "hr"}:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            while self.stack.pop() != tag:
                pass

    def handle_data(self, data):
        if self.stack:
            self.text.setdefault(self.stack[-1], []).append(data)

    def named(self, tag: str) -> list[dict[str, str | None]]:
        return [a for t, a in self.tags if t == tag]


def _parse(text: str) -> _Page:
    page = _Page()
    page.feed(text)
    page.close()
    return page


def _assert_inert(page: _Page) -> None:
    """No script, no external resource, no event handler, nothing that loads."""
    for tag in ("script", "iframe", "object", "embed", "img", "link", "base", "form", "svg", "math"):
        assert not page.named(tag), tag
    for tag, attrs in page.tags:
        for name in attrs:
            assert not name.startswith("on"), (tag, name)
            assert name not in {"src", "href", "action", "srcset", "formaction", "background"}, (tag, name)


class TestHtml:
    def test_document(self, result, contract):
        page = _parse(to_html(result, contract))
        assert page.doctype.lower() == "doctype html"
        assert page.named("html") == [{"lang": "en"}]
        assert len(page.named("title")) == 1
        assert "".join(page.text["title"]) == "Akad evidence report: financing_book v2.1.0"
        assert len(page.named("style")) == 1
        assert {"charset": "utf-8"} in page.named("meta")
        csp = [m for m in page.named("meta") if m.get("http-equiv") == "Content-Security-Policy"]
        assert csp and "default-src 'none'" in (csp[0]["content"] or "")
        assert "script-src" not in (csp[0]["content"] or "")
        _assert_inert(page)

    def test_sections_and_tables(self, result, contract):
        page = _parse(to_html(result, contract))
        assert [t for t, _ in page.tags if t in ("header", "main", "footer")] == ["header", "main", "footer"]
        assert page.text["h2"] == ["Run", "Clauses", "Rules and sources", "Evidence status"]
        for section in page.named("section"):
            assert section["aria-labelledby"] in {"run", "clauses", "rules", "evidence"}
        assert all(th.get("scope") in ("col", "row") for th in page.named("th"))
        assert len(page.named("caption")) == len(page.named("table"))
        rows = [a["id"] for a in page.named("tr") if (a.get("id") or "").startswith("clause-")]
        assert rows == [f"clause-{n}" for n in range(1, len(result.clause_results) + 1)]

    def test_content(self, result, contract):
        text = to_html(result, contract)
        page = _parse(text)
        cells = " ".join(page.text.get("td", []))
        for expected in (
            "0123456789abcdef0123456789abcdef", "2026-12-13T09:30:00+00:00", "1234 ms", "data/financing_book.parquet",
            "Risk Data <risk-data@example.com>", "Regulatory Reporting <regrep@example.com>", "bnm, financing",
            "on_breach: warn", "schema_version 1.2", "waived", "2030-01-01 to ...",
        ):
            assert expected in cells, expected
        sources = " ".join(page.text["li"])
        assert "BNM Financing PD, ref BNM/RH/PD 028-3, clause 10.2 (VERIFIED, version 2019-03-21)" in sources
        assert "Internal credit policy (INFERRED)" in sources
        badges = [a for a in page.named("span") if "status" in (a.get("class") or "").split()]
        assert {a["class"] for a in badges} >= {
            "status s-pass", "status s-fail", "status s-error", "status s-skipped", "status s-warn",
        }
        assert "".join(page.text["caption"]).count("Violating keys") == 2
        assert re.search(r"<th scope=\"row\">Overall status</th><td>BREACH</td>", text)

    def test_without_contract(self, result):
        page = _parse(to_html(result))
        assert page.text["h2"] == ["Run", "Clauses", "Evidence status"]
        cells = " ".join(page.text["td"])
        assert "Owner" not in " ".join(page.text["th"])
        # Evidence status still counts the rule clauses' own sources.
        assert "VERIFIED" in cells and "NO-SOURCE" in cells

    def test_prints(self, result, contract):
        style = "".join(_parse(to_html(result, contract)).text["style"])
        assert "@media print" in style and "break-inside:avoid" in style

    def test_run_error(self):
        failed = ValidationResult(
            contract_name="c", contract_version="1.0.0", dataset_location="x.parquet",
            validated_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC), overall_status=OverallStatus.ERROR,
            error_message="Failed to read dataset: <no such file>", run_id="a" * 32,
        )
        page = _parse(to_html(failed))
        assert "Run error" in page.text["h2"]
        assert page.text["pre"] == ["Failed to read dataset: <no such file>"]
        assert "No clause was checked." in page.text["p"]
        assert "not read" in page.text["td"]


# ─── values from the data are inert ───────────────────────────────────────────

@pytest.fixture(scope="module")
def hostile(contract) -> ValidationResult:
    res = DataContractValidator(contract=contract).validate_dataframe(_frame(XSS, ATTR_XSS))
    return replace(res, contract_name="<script>name()</script>", dataset_location=ATTR_XSS)


class TestEscaping:
    def test_html(self, hostile, contract):
        text = to_html(hostile, contract)
        assert "<script" not in text.lower()
        assert "<img" not in text.lower()
        page = _parse(text)
        _assert_inert(page)
        cells = " ".join(page.text["td"])
        assert XSS in cells and ATTR_XSS in cells            # shown as text
        assert "<script>name()</script>" in "".join(page.text["title"])

    def test_markdown(self, hostile, contract):
        text = to_markdown(hostile, contract)
        assert "<script" not in text.lower() and "<img" not in text.lower()
        assert "&lt;script&gt;" in text
        # The row with a | in it does not add a column.
        evil = replace(hostile, clause_results=[replace(hostile.clause_results[0], message="a | b\nc [x](javascript:1)")])
        line = next(ln for ln in to_markdown(evil).splitlines() if ln.startswith("| 1 |"))
        assert len(re.findall(r"(?<!\\)\|", line)) == 9 and "\\|" in line and "<br>" in line and "\\[x\\]" in line

    def test_junit(self, hostile):
        text = to_junit_xml(hostile)
        root = _xml(text)
        assert "<script" not in text
        suite = root.find("testsuite")
        assert suite is not None and suite.get("name") == "<script>name()</script>"
        failures = " ".join(f.get("message", "") + (f.text or "") for f in root.iter("failure"))
        assert XSS in failures and ATTR_XSS in failures

    def test_control_characters_keep_the_xml_valid(self, result):
        bad = replace(result, clause_results=[replace(result.clause_results[3], message="bell \x07 esc \x1b[31m")])
        root = _xml(to_junit_xml(bad))
        failure = root.find("testsuite/testcase/failure")
        assert failure is not None and failure.get("message") == "bell � esc �[31m"


# ─── JUnit structure ──────────────────────────────────────────────────────────

_INT = re.compile(r"^\d+$")
_SECONDS = re.compile(r"^\d+(\.\d+)?$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")


def _check_junit(text: str) -> ET.Element:
    """The structure of the common JUnit XSD (Jenkins/Ant junit-10): one
    testsuites root, testsuite with counts that add up, properties first,
    then testcases, each with at most one failure/error/skipped."""
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    root = _xml(text)
    assert root.tag == "testsuites"
    assert set(root.attrib) <= {"name", "tests", "failures", "errors", "skipped", "disabled", "time"}
    suites = list(root)
    assert [s.tag for s in suites] == ["testsuite"]
    suite = suites[0]
    assert {"name", "tests", "failures", "errors", "skipped", "time", "timestamp"} <= set(suite.attrib)
    assert set(suite.attrib) <= {
        "name", "tests", "failures", "errors", "skipped", "disabled", "time", "timestamp", "hostname", "id",
        "package", "file",
    }
    for attr in ("tests", "failures", "errors", "skipped"):
        assert _INT.match(suite.get(attr, "")) and suite.get(attr) == root.get(attr), attr
    assert _SECONDS.match(suite.get("time", "")) and _TIMESTAMP.match(suite.get("timestamp", ""))
    tags = [child.tag for child in suite]
    assert tags[0] == "properties" and set(tags[1:]) <= {"testcase", "system-out", "system-err"}
    properties = suite.find("properties")
    assert properties is not None
    for prop in properties:
        assert prop.tag == "property" and set(prop.attrib) == {"name", "value"}
    cases = suite.findall("testcase")
    counts = {"failure": 0, "error": 0, "skipped": 0}
    for case in cases:
        assert {"name", "classname", "time"} <= set(case.attrib) and _SECONDS.match(case.get("time", ""))
        children = [c.tag for c in case]
        assert set(children) <= {"failure", "error", "skipped", "system-out", "system-err"}
        outcome = [c for c in children if c in counts]
        assert len(outcome) <= 1
        for tag in outcome:
            counts[tag] += 1
        for element in case:
            if element.tag in ("failure", "error"):
                assert "message" in element.attrib and "type" in element.attrib
    assert int(suite.get("tests", -1)) == len(cases)
    assert int(suite.get("failures", -1)) == counts["failure"]
    assert int(suite.get("errors", -1)) == counts["error"]
    assert int(suite.get("skipped", -1)) == counts["skipped"]
    return root


class TestJunit:
    def test_structure_and_mapping(self, result):
        root = _check_junit(to_junit_xml(result))
        suite = root.find("testsuite")
        assert suite is not None
        assert suite.get("name") == "financing_book" and suite.get("timestamp") == "2026-12-13T09:30:00"
        assert suite.get("time") == "1.234"
        cases = suite.findall("testcase")
        assert len(cases) == len(result.clause_results)
        for case, clause in zip(cases, result.clause_results, strict=True):
            outcome = [c.tag for c in case]
            expected = {
                "FAIL": ["failure"], "ERROR": ["error"], "SKIPPED": ["skipped"], "PASS": [], "WARN": ["system-out"],
            }[clause.status]
            assert outcome == expected, case.get("name")
            assert case.get("classname") == "akad.financing_book"
        names = [c.get("name") for c in cases]
        assert "quality.min_value(profit_rate)" in names and "volume.min_rows" in names
        props = {p.get("name"): p.get("value") for p in suite.iter("property")}
        assert props["akad.run_id"] == result.run_id and props["akad.overall_status"] == "BREACH"
        assert props["akad.row_count"] == "4"

    def test_failure_detail(self, result):
        root = _xml(to_junit_xml(result))
        case = next(c for c in root.iter("testcase") if c.get("name") == "business_rule(rate_cap)")
        failure = case.find("failure")
        assert failure is not None and failure.get("type") == "FAIL"
        assert "Source: BNM Financing PD, ref BNM/RH/PD 028-3, clause 10.2" in (failure.text or "")
        assert "contract_id=C2" in (failure.text or "")

    def test_warn_passes_with_a_note(self, result):
        """WARN (#58, a check set to on_fail: warn) is a passing test with a note."""
        warn = replace(result.clause_results[0], status=ClauseStatus.WARN, message="close to the limit")
        res = replace(result, clause_results=[warn, *result.clause_results[1:]])
        root = _check_junit(to_junit_xml(res))
        case = root.find("testsuite/testcase")
        assert case is not None and [c.tag for c in case] == ["system-out"]
        assert (case.findtext("system-out") or "").startswith("Status WARN: close to the limit")
        assert '<span class="status s-warn">WARN</span>' in to_html(res)

    def test_unknown_status_passes_with_a_note(self, result):
        """A status added in a later release is a passing test with a note."""
        later = replace(result.clause_results[0], status="LATER", message="a new status")
        res = replace(result, clause_results=[later, *result.clause_results[1:]])
        root = _check_junit(to_junit_xml(res))
        case = root.find("testsuite/testcase")
        assert case is not None and [c.tag for c in case] == ["system-out"]
        assert (case.findtext("system-out") or "").startswith("Status LATER: a new status")
        # The reports show it too, with the neutral style.
        assert '<span class="status s-other">LATER</span>' in to_html(res)
        assert "1 LATER" in to_markdown(res)

    def test_run_error_is_one_errored_test(self):
        failed = ValidationResult(
            contract_name="c", contract_version="1.0.0", dataset_location="x.parquet",
            validated_at=dt.datetime(2026, 1, 1), overall_status=OverallStatus.ERROR,
            error_message="Failed to read dataset: nope",
        )
        root = _check_junit(to_junit_xml(failed))
        case = root.find("testsuite/testcase")
        assert case is not None and case.get("name") == "run"
        error = case.find("error")
        assert error is not None and error.get("message") == "Failed to read dataset: nope"

    def test_empty_run(self):
        empty = ValidationResult(
            contract_name="c", contract_version="1.0.0", dataset_location="", overall_status=OverallStatus.COMPLIANT,
            validated_at=dt.datetime(2026, 1, 1),
        )
        root = _check_junit(to_junit_xml(empty))
        assert root.get("tests") == "0"


# ─── files ────────────────────────────────────────────────────────────────────

class TestFiles:
    @pytest.mark.parametrize(("name", "fmt"), [
        ("r.html", ReportFormat.html), ("r.HTM", ReportFormat.html), ("a/b/r.md", ReportFormat.md),
        ("r.markdown", ReportFormat.md),
    ])
    def test_format_for_path(self, name, fmt):
        assert format_for_path(name) == fmt

    @pytest.mark.parametrize("name", ["r.txt", "report", "r.xml"])
    def test_format_for_path_refuses(self, name):
        with pytest.raises(ValueError, match="--report-format html\\|md"):
            format_for_path(name)

    def test_write_report(self, tmp_path, result, contract):
        assert write_report(result, tmp_path / "r.md", contract=contract).read_text(encoding="utf-8") == \
            to_markdown(result, contract)
        assert write_report(result, tmp_path / "r.txt", "html").read_text(encoding="utf-8") == to_html(result)

    def test_write_results_dir(self, tmp_path, result, contract):
        out = tmp_path / "a" / "b"
        written = write_results_dir(result, out, contract=contract, report_format="html")
        assert [p.name for p in written] == [f"{result.run_id}.json", "junit.xml", "report.html"]
        assert json.loads(written[0].read_text(encoding="utf-8")) == result.to_dict()
        assert written[1].read_text(encoding="utf-8") == to_junit_xml(result)
        assert written[2].read_text(encoding="utf-8") == to_html(result, contract)
        assert sorted(p.name for p in out.iterdir()) == sorted(p.name for p in written)

    @pytest.mark.parametrize(("run_id", "name"), [
        (None, "result.json"), ("../evil", "result.json"), ("a/b", "result.json"), ("", "result.json"),
        ("run-1.2_x", "run-1.2_x.json"),
    ])
    def test_result_file_name(self, result, run_id, name):
        assert result_file_name(replace(result, run_id=run_id)) == name


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _cli_contract(tmp_path: Path, frame: pd.DataFrame | None = None, *, on_breach: str = "warn") -> Path:
    data = tmp_path / "book.parquet"
    (frame if frame is not None else _frame()).to_parquet(data)
    text = CONTRACT.read_text(encoding="utf-8")
    text = text.replace("location: data/financing_book.parquet", f"location: {data.as_posix()}")
    text = text.replace("on_breach: warn", f"on_breach: {on_breach}")
    path = tmp_path / "contract.yaml"
    path.write_text(text, encoding="utf-8")
    return path


class TestCli:
    @pytest.mark.parametrize(("name", "tag"), [("evidence.html", "<!DOCTYPE html>"), ("evidence.md", "# Akad evidence")])
    def test_report_from_extension(self, tmp_path, name, tag):
        path = _cli_contract(tmp_path)
        report = tmp_path / name
        res = runner.invoke(app, ["validate", "-c", str(path), "--report", str(report)])
        assert res.exit_code == 1, res.output            # the breach still decides the exit code
        assert report.read_text(encoding="utf-8").startswith(tag)
        assert f"Wrote {report}" in res.output
        assert "Rules and sources" in report.read_text(encoding="utf-8")   # the contract was passed

    def test_report_format_wins_over_extension(self, tmp_path):
        path = _cli_contract(tmp_path)
        report = tmp_path / "evidence.txt"
        res = runner.invoke(app, ["validate", "-c", str(path), "--report", str(report), "--report-format", "md"])
        assert res.exit_code == 1, res.output
        assert report.read_text(encoding="utf-8").startswith("# Akad evidence report")

    def test_results_dir_matches_json_output(self, tmp_path):
        path = _cli_contract(tmp_path)
        out = tmp_path / "results"
        res = runner.invoke(app, ["validate", "-c", str(path), "-o", "json", "--results-dir", str(out)])
        assert res.exit_code == 1, res.output
        printed = json.loads(res.stdout)                  # -o json: stdout is only the JSON
        files = sorted(p.name for p in out.iterdir())
        assert files == sorted([f"{printed['run_id']}.json", "junit.xml"])
        assert json.loads((out / f"{printed['run_id']}.json").read_text(encoding="utf-8")) == printed
        _check_junit((out / "junit.xml").read_text(encoding="utf-8"))

    def test_report_format_alone_writes_into_the_results_dir(self, tmp_path):
        path = _cli_contract(tmp_path)
        out = tmp_path / "results"
        res = runner.invoke(app, ["validate", "-c", str(path), "--results-dir", str(out), "--report-format", "html"])
        assert res.exit_code == 1, res.output
        assert (out / "report.html").read_text(encoding="utf-8").startswith("<!DOCTYPE html>")

    def test_report_and_results_dir(self, tmp_path):
        path = _cli_contract(tmp_path)
        out = tmp_path / "results"
        report = tmp_path / "r.md"
        res = runner.invoke(app, ["validate", "-c", str(path), "--results-dir", str(out), "--report", str(report)])
        assert res.exit_code == 1, res.output
        assert report.exists() and not (out / "report.md").exists() and (out / "junit.xml").exists()

    def test_compliant_run_exits_zero(self, tmp_path):
        frame = _frame("ijarah")
        frame["profit_rate"] = [5.0, 6.0, 7.0, 8.0]
        text = CONTRACT.read_text(encoding="utf-8").replace("    effective_from: 2030-01-01\n", "")
        path = _cli_contract(tmp_path, frame)
        path.write_text(
            text.replace("location: data/financing_book.parquet", f"location: {(tmp_path / 'book.parquet').as_posix()}")
            .replace("  max_drop_percentage: 50\n", ""),
            encoding="utf-8",
        )
        out = tmp_path / "results"
        res = runner.invoke(app, ["validate", "-c", str(path), "--results-dir", str(out)])
        assert res.exit_code == 0, res.output
        root = _check_junit((out / "junit.xml").read_text(encoding="utf-8"))
        assert root.get("failures") == "0" and root.get("errors") == "0"

    def test_on_breach_fail_still_writes(self, tmp_path):
        path = _cli_contract(tmp_path, on_breach="fail")
        report = tmp_path / "r.html"
        res = runner.invoke(app, ["validate", "-c", str(path), "--report", str(report)])
        assert res.exit_code == 1, res.output
        assert report.exists()

    def test_unreadable_dataset_is_reported(self, tmp_path):
        path = _cli_contract(tmp_path)
        (tmp_path / "book.parquet").unlink()
        out = tmp_path / "results"
        res = runner.invoke(app, ["validate", "-c", str(path), "--results-dir", str(out), "--report-format", "md"])
        assert res.exit_code == 2, res.output
        root = _check_junit((out / "junit.xml").read_text(encoding="utf-8"))
        assert root.get("errors") == "1"
        assert "## Run error" in (out / "report.md").read_text(encoding="utf-8")

    def test_redaction_covers_every_file(self, tmp_path):
        secret = "SECRET-PRODUCT-77"
        path = _cli_contract(tmp_path, _frame(secret, "KEY-SECRET-C4"))
        out = tmp_path / "results"
        report = tmp_path / "r.html"
        res = runner.invoke(app, [
            "validate", "-c", str(path), "--redact", "--results-dir", str(out), "--report", str(report),
        ])
        assert res.exit_code == 1, res.output
        assert secret not in res.output
        md = tmp_path / "r.md"
        res = runner.invoke(app, ["validate", "-c", str(path), "--redact", "--report", str(md)])
        assert res.exit_code == 1, res.output
        files = [report, md, *out.iterdir()]
        assert len(files) == 4
        for file in files:
            text = file.read_text(encoding="utf-8")
            assert secret not in text and "KEY-SECRET-C4" not in text, file.name
            assert "REDACTED" in text, file.name

    def test_redaction_from_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        path = _cli_contract(tmp_path, _frame("SECRET-PRODUCT-77"))
        report = tmp_path / "r.md"
        res = runner.invoke(app, ["validate", "-c", str(path), "--report", str(report)])
        assert res.exit_code == 1, res.output
        assert "SECRET-PRODUCT-77" not in report.read_text(encoding="utf-8")

    def test_no_redact_keeps_values(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        path = _cli_contract(tmp_path, _frame("VISIBLE-PRODUCT"))
        report = tmp_path / "r.md"
        res = runner.invoke(app, ["validate", "-c", str(path), "--no-redact", "--report", str(report)])
        assert res.exit_code == 1, res.output
        assert "VISIBLE\\-PRODUCT" in report.read_text(encoding="utf-8") or \
            "VISIBLE-PRODUCT" in report.read_text(encoding="utf-8")

    def test_unknown_extension_fails_before_the_run(self, tmp_path):
        path = _cli_contract(tmp_path)
        res = runner.invoke(app, ["validate", "-c", str(path), "--report", str(tmp_path / "r.txt")])
        assert res.exit_code == 2
        assert res.stderr.startswith("Error: --report: cannot tell the report format")
        assert "Traceback" not in res.output
        assert "BREACH" not in res.stdout                  # nothing was run

    def test_report_format_needs_a_destination(self, tmp_path):
        path = _cli_contract(tmp_path)
        res = runner.invoke(app, ["validate", "-c", str(path), "--report-format", "html"])
        assert res.exit_code == 2
        assert res.stderr.strip() == "Error: --report-format needs --report PATH or --results-dir DIR"

    def test_bad_report_format_is_a_usage_error(self):
        res = runner.invoke(app, ["validate", "-c", "x.yaml", "--report-format", "pdf"])
        assert res.exit_code == 2
        assert "pdf" in res.output

    def test_unwritable_report_exits_two(self, tmp_path):
        path = _cli_contract(tmp_path)
        report = tmp_path / "missing-dir" / "r.html"
        res = runner.invoke(app, ["validate", "-c", str(path), "--report", str(report)])
        assert res.exit_code == 2
        assert res.stderr.startswith("Error: cannot write ")
        assert "Traceback" not in res.output

    def test_unwritable_results_dir_exits_two(self, tmp_path):
        path = _cli_contract(tmp_path)
        blocker = tmp_path / "file"
        blocker.write_text("x", encoding="utf-8")
        res = runner.invoke(app, ["validate", "-c", str(path), "--results-dir", str(blocker / "sub")])
        assert res.exit_code == 2
        assert res.stderr.startswith("Error: cannot write ")


def test_redacted_result_renders_without_data(result, contract):
    """The SDK route: redact_result() before rendering."""
    redacted = redact_result(result)
    for text in (to_html(redacted, contract), to_markdown(redacted, contract), to_junit_xml(redacted)):
        assert "alert" not in text and "C2" not in text
