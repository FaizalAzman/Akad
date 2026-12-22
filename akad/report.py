"""Static reports of a validation run: HTML, Markdown and JUnit XML.

:func:`to_html` and :func:`to_markdown` render one evidence page per run:
the contract's metadata, the run (id, dataset, time, rows), every clause with
its status, expected and observed values, violating keys and regulatory
source, and, when the contract is given, every rule with its severity,
override column, effective dates and the evidence status of its sources.
:func:`to_junit_xml` gives one ``<testsuite>`` per run and one ``<testcase>``
per clause, for CI systems. :func:`write_results_dir` writes the JSON result,
``junit.xml`` and optionally a report into a directory.

The functions render the result they are given: pass the copy from
:func:`akad.secrets.redact_result` to keep data values out of a report.
Every value is escaped for its format, since observed values and violating
keys come from the data. The HTML page needs no script, stylesheet or font
from elsewhere, and its Content-Security-Policy blocks any script.
``ValidationResult.to_html()``, ``to_markdown()`` and ``to_junit_xml()``
call these functions.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from akad import outputs
from akad.models.result import (
    RESULT_SCHEMA_VERSION,
    ClauseResult,
    ClauseStatus,
    ValidationResult,
    _iso_utc,
    json_safe,
)

if TYPE_CHECKING:
    from akad.models.contract import DataContract, RuleMeta


class ReportFormat(StrEnum):
    """Formats of :func:`write_report` (``akad validate --report-format``)."""

    html = "html"
    md = "md"


REPORT_EXTENSIONS: dict[str, ReportFormat] = {
    ".html": ReportFormat.html,
    ".htm": ReportFormat.html,
    ".md": ReportFormat.md,
    ".markdown": ReportFormat.md,
}
"""File extensions :func:`format_for_path` recognises (case ignored)."""

JUNIT_FILE = "junit.xml"
NO_SOURCE = "NO-SOURCE"
_EVIDENCE_CAPTION = f"Sources of the rules by evidence status ({NO_SOURCE}: a rule without a source)"
_RULE_CLAUSE_TYPES = frozenset({
    "business_rule", "row_rule", "aggregate_rule", "reconciliation_rule", "temporal_rule", "transition_rule",
})
# Statuses with their own colour; any other (a status added later) is shown
# with a neutral style and, in JUnit, as a passing test with a note.
_KNOWN_STATUSES = frozenset({"PASS", "FAIL", "WARN", "ERROR", "SKIPPED", "COMPLIANT", "BREACH"})


def format_for_path(path: str | Path) -> ReportFormat:
    """The report format of *path*, from its extension (``.html``, ``.htm``,
    ``.md``, ``.markdown``). Raises :class:`ValueError` for any other."""
    name = path.partition("?")[0] if isinstance(path, str) and outputs.is_uri(path) else path
    suffix = Path(name).suffix.lower()
    try:
        return REPORT_EXTENSIONS[suffix]
    except KeyError:
        raise ValueError(
            f"cannot tell the report format of {str(path)!r} from its extension: use "
            f"{', '.join(REPORT_EXTENSIONS)}, or give the format (--report-format html|md)"
        ) from None


# ─── the content of a report, shared by HTML and Markdown ─────────────────────

def _status(value: Any) -> str:
    """A status as text: the enum value, or the value itself for a status
    this module does not know."""
    return str(getattr(value, "value", value))


def _text(value: Any) -> str:
    """*value* as one line of text: strings as they are, ``key=value; ...``
    for objects, JSON for anything else, ``""`` for None."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return "; ".join(f"{k}={_text(v) if isinstance(v, str) else _json(v)}" for k, v in value.items())
    return _json(value)


def _json(value: Any) -> str:
    return json.dumps(json_safe(value), ensure_ascii=False)


def _source_text(source: Mapping[str, Any]) -> str:
    """``BNM PD 2019, ref BNM/RH/PD 029-1, clause 8.2 (VERIFIED, version 2019-03-21)``."""
    parts = [str(source.get("doc") or "")]
    if source.get("ref"):
        parts.append(f"ref {source['ref']}")
    if source.get("clause"):
        parts.append(f"clause {source['clause']}")
    notes = [str(source.get("status") or "")]
    if source.get("version_date"):
        notes.append(f"version {source['version_date']}")
    if source.get("quote_sha256"):
        notes.append(f"quote sha256 {source['quote_sha256']}")
    return ", ".join(p for p in parts if p) + " (" + ", ".join(n for n in notes if n) + ")"


@dataclass(frozen=True)
class _Rule:
    name:           str
    section:        str
    severity:       str
    on_fail:        str
    override:       str
    effective_from: str
    effective_to:   str
    description:    str
    sources:        list[dict[str, Any]]

    @property
    def effective(self) -> str:
        if not (self.effective_from or self.effective_to):
            return ""
        return f"{self.effective_from or '...'} to {self.effective_to or '...'}"

    @property
    def detail(self) -> str:
        """``hard``, ``soft, override column waived, in force 2024-01-01 to ...``;
        ``on_fail warn`` for a rule whose violation is a warning."""
        parts = [self.severity]
        if self.on_fail == "warn":
            parts.append("on_fail warn")
        if self.override:
            parts.append(f"override column {self.override}")
        if self.effective:
            parts.append(f"in force {self.effective}")
        return ", ".join(parts)


def _rule_info(section: str, rule: RuleMeta) -> _Rule:
    return _Rule(
        name=rule.name,
        section=section,
        severity=rule.severity,
        on_fail=rule.on_fail,
        override=rule.override_column or "",
        effective_from=rule.effective_from.isoformat() if rule.effective_from else "",
        effective_to=rule.effective_to.isoformat() if rule.effective_to else "",
        description=rule.description or "",
        sources=[s.model_dump(mode="json", exclude_none=True) for s in rule.sources],
    )


def _rule_name(c: ClauseResult) -> str | None:
    """The rule a clause reports on, or None for a clause that is not a rule."""
    if c.rule_id:
        return c.rule_id
    if c.clause_type.removesuffix(".error") in _RULE_CLAUSE_TYPES:
        return c.clause_target
    return None


@dataclass(frozen=True)
class _Clause:
    number:   int
    status:   str
    type:     str
    target:   str
    expected: str
    observed: str
    message:  str
    sources:  list[dict[str, Any]]
    rule:     _Rule | None
    keys:     list[dict[str, Any]] | None
    is_rule:  bool

    @property
    def name(self) -> str:
        """``quality.min_value(amount)``, as in Akad's exception messages."""
        return f"{self.type}({self.target})" if self.target else self.type


@dataclass(frozen=True)
class _Report:
    title:    str
    status:   str
    run:      list[tuple[str, str]]
    counts:   dict[str, int]
    error:    str
    clauses:  list[_Clause]
    rules:    list[tuple[_Rule, str]] = field(default_factory=list)  # (rule, status in this run)
    evidence: list[tuple[str, int]] = field(default_factory=list)    # (source status, number)
    has_contract: bool = False
    version:  str = ""


def _clause_counts(result: ValidationResult) -> dict[str, int]:
    """Clauses per status, every :class:`ClauseStatus` included; a status
    this module does not know is counted too, after them."""
    counts = dict.fromkeys((s.value for s in ClauseStatus), 0)
    for c in result.clause_results:
        status = _status(c.status)
        counts[status] = counts.get(status, 0) + 1
    return counts


def _counts_text(counts: Mapping[str, int]) -> str:
    total = sum(counts.values())
    return f"{total} ({', '.join(f'{n} {s}' for s, n in counts.items())})"


def _run_rows(result: ValidationResult, contract: DataContract | None) -> list[tuple[str, str]]:
    from akad import __version__

    rows: list[tuple[str, str]] = [
        ("Contract", result.contract_name),
        ("Contract version", result.contract_version),
    ]
    if contract is not None:
        meta = contract.metadata
        if meta.description:
            rows.append(("Description", meta.description))
        rows.append(("Owner", f"{meta.owner.team} <{meta.owner.email}>"))
        if meta.tags:
            rows.append(("Tags", ", ".join(meta.tags)))
        if contract.consumers:
            rows.append(("Consumers", ", ".join(f"{c.team} <{c.email}>" for c in contract.consumers)))
    rows.append(("Dataset", result.dataset_location))
    if contract is not None:
        rows.append(("Dataset format", contract.dataset.format))
        if contract.datasets:
            rows.append((
                "Further datasets",
                ", ".join(f"{alias} ({spec.format})" for alias, spec in contract.datasets.items()),
            ))
    rows += [
        ("Run id", result.run_id or ""),
        ("Validated at (UTC)", _iso_utc(result.validated_at)),
        ("Duration", f"{result.duration_ms:.0f} ms" if result.duration_ms is not None else ""),
        ("Rows checked", str(result.row_count) if result.row_count is not None else "not read"),
        ("Overall status", _status(result.overall_status)),
        ("Clauses", _counts_text(_clause_counts(result))),
    ]
    if contract is not None:
        on_error = contract.on_error or f"{contract.on_breach} (follows on_breach)"
        rows.append(("Gates in the contract", f"on_breach: {contract.on_breach}, on_error: {on_error}"))
    rows += [
        ("Result format", f"schema_version {RESULT_SCHEMA_VERSION}"),
        ("Generated by", f"Akad {__version__}"),
    ]
    return rows


def _build(result: ValidationResult, contract: DataContract | None) -> _Report:
    from akad import __version__

    rules = {rule.name: _rule_info(section, rule) for section, rule in contract.all_rules} if contract else {}
    clauses: list[_Clause] = []
    rule_status: dict[str, str] = {}
    for number, c in enumerate(result.clause_results, start=1):
        name = _rule_name(c)
        rule = rules.get(name) if name else None
        status = _status(c.status)
        if name:
            rule_status.setdefault(name, status)
        clauses.append(_Clause(
            number=number,
            status=status,
            type=c.clause_type,
            target=c.clause_target or "",
            expected=_text(c.expected),
            observed=_text(c.observed),
            message=c.message,
            sources=list(c.source) if c.source else (rule.sources if rule else []),
            rule=rule,
            keys=c.violating_keys,
            is_rule=name is not None,
        ))

    evidence: Counter[str] = Counter()
    if contract is not None:
        for rule in rules.values():
            evidence.update([str(s.get("status")) for s in rule.sources] or [NO_SOURCE])
    else:
        for clause in clauses:
            if clause.is_rule:
                evidence.update([str(s.get("status")) for s in clause.sources] or [NO_SOURCE])

    status = _status(result.overall_status)
    return _Report(
        title=f"Akad evidence report: {result.contract_name} v{result.contract_version}",
        status=status,
        run=_run_rows(result, contract),
        counts=_clause_counts(result),
        error=result.error_message or "",
        clauses=clauses,
        rules=[(r, rule_status.get(r.name, "not run")) for r in rules.values()],
        evidence=sorted(evidence.items(), key=lambda item: (item[0] == NO_SOURCE, item[0])),
        has_contract=contract is not None,
        version=__version__,
    )


def _key_columns(keys: Sequence[Mapping[str, Any]]) -> list[str]:
    columns: list[str] = []
    for key in keys:
        columns += [str(k) for k in key if str(k) not in columns]
    return columns


def _key_cell(key: Mapping[str, Any], column: str) -> str:
    value = {str(k): v for k, v in key.items()}.get(column)
    return value if isinstance(value, str) else ("" if value is None else _json(value))


# ─── HTML ─────────────────────────────────────────────────────────────────────

_CSS = """
:root{color-scheme:light}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1a1a1a;
background:#fff;line-height:1.45;margin:2rem auto;max-width:80rem;padding:0 1rem}
h1{font-size:1.6rem;margin:0 0 .5rem}
h2{font-size:1.25rem;margin:2rem 0 .6rem;padding-bottom:.25rem;border-bottom:1px solid #bbb}
table{border-collapse:collapse;width:100%;font-size:.9rem;margin:.25rem 0 1rem}
caption{text-align:left;font-weight:600;padding:.25rem 0}
th,td{border:1px solid #aaa;padding:.35rem .5rem;text-align:left;vertical-align:top;overflow-wrap:anywhere}
th{background:#f0f0f0}
table.run th{width:14rem}
table.keys{font-size:.85rem;margin:.4rem 0 0;width:auto}
.status{display:inline-block;font-weight:700;padding:0 .4rem;border:1px solid currentColor;border-radius:.25rem;
white-space:nowrap}
.s-pass,.s-compliant{color:#0b5e26;background:#e6f4ea}
.s-fail,.s-breach{color:#9b0c0c;background:#fde8e8}
.s-error{color:#6e3700;background:#fff0dc}
.s-warn{color:#5c4400;background:#fff6c7}
.s-skipped{color:#333;background:#ececec}
.s-other{color:#173a80;background:#e6edfb}
.muted{color:#4d4d4d}
ul.sources{margin:0;padding-left:1.1rem}
pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:0;font-family:ui-monospace,Consolas,monospace}
footer{margin-top:2rem;font-size:.85rem;color:#4d4d4d}
@media print{
body{margin:0;max-width:none;font-size:9.5pt}
h2{break-after:avoid}
tr{break-inside:avoid}
thead{display:table-header-group}
.status,th{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
""".strip()

_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; form-action 'none'; base-uri 'none'"


def _e(value: Any) -> str:
    """*value* escaped for HTML text and attribute values."""
    return html.escape(str(value), quote=True)


def _badge(status: str) -> str:
    css = f"s-{status.lower()}" if status in _KNOWN_STATUSES else "s-other"
    return f'<span class="status {css}">{_e(status)}</span>'


_DASH = '<span class="muted">-</span>'


def _cell(text: str) -> str:
    return f"<td>{_e(text) if text else _DASH}</td>"


def _html_sources(sources: list[dict[str, Any]]) -> str:
    if not sources:
        return _DASH
    return '<ul class="sources">' + "".join(f"<li>{_e(_source_text(s))}</li>" for s in sources) + "</ul>"


def _html_keys(keys: list[dict[str, Any]]) -> str:
    columns = _key_columns(keys)
    head = "".join(f'<th scope="col">{_e(c)}</th>' for c in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{_e(_key_cell(key, c))}</td>" for c in columns) + "</tr>" for key in keys
    )
    return (
        f'<table class="keys"><caption>Violating keys ({len(keys)})</caption>'
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
    )


def _html_clause(c: _Clause) -> str:
    what = f"<strong>{_e(c.type)}</strong>"
    if c.target:
        what += f"<br>{_e(c.target)}"
    if c.rule is not None:
        what += f'<br><span class="muted">{_e(c.rule.detail)}</span>'
    message = _e(c.message) if c.message else ""
    if c.keys:
        message += _html_keys(c.keys)
    return (
        f'<tr id="clause-{c.number}"><td>{c.number}</td><td>{_badge(c.status)}</td><td>{what}</td>'
        f"{_cell(c.expected)}{_cell(c.observed)}<td>{message or _DASH}</td>"
        f"<td>{_html_sources(c.sources)}</td></tr>"
    )


def _html_table(caption: str, columns: Sequence[str], rows: Sequence[str], css: str = "") -> str:
    head = "".join(f'<th scope="col">{_e(c)}</th>' for c in columns)
    cls = f' class="{css}"' if css else ""
    return (
        f"<table{cls}><caption>{_e(caption)}</caption><thead><tr>{head}</tr></thead>"
        f"<tbody>\n{chr(10).join(rows)}\n</tbody></table>"
    )


def to_html(result: ValidationResult, contract: DataContract | None = None) -> str:
    """The run as one self-contained HTML page (inline CSS, no script, no
    external resource). *contract*, when given, adds its metadata and the
    rules section. Every value is HTML-escaped."""
    r = _build(result, contract)
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="generator" content="Akad">',
        f"<title>{_e(r.title)}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        "<header>",
        f"<h1>{_e(r.title)}</h1>",
        f"<p>Overall status: {_badge(r.status)} &middot; Clauses: {_e(_counts_text(r.counts))}</p>",
        "</header>",
        "<main>",
        '<section aria-labelledby="run">',
        '<h2 id="run">Run</h2>',
        '<table class="run"><caption>Contract and run</caption><tbody>',
        *(f'<tr><th scope="row">{_e(label)}</th>{_cell(value)}</tr>' for label, value in r.run),
        "</tbody></table>",
        "</section>",
    ]
    if r.error:
        parts += [
            '<section aria-labelledby="run-error">',
            '<h2 id="run-error">Run error</h2>',
            f"<pre>{_e(r.error)}</pre>",
            "</section>",
        ]
    parts += ['<section aria-labelledby="clauses">', '<h2 id="clauses">Clauses</h2>']
    if r.clauses:
        parts.append(_html_table(
            f"Every clause checked ({len(r.clauses)})",
            ["#", "Status", "Clause", "Expected", "Observed", "Message", "Source"],
            [_html_clause(c) for c in r.clauses],
            "clauses",
        ))
    else:
        parts.append("<p>No clause was checked.</p>")
    parts.append("</section>")
    if r.has_contract:
        parts += ['<section aria-labelledby="rules">', '<h2 id="rules">Rules and sources</h2>']
        if r.rules:
            parts.append(_html_table(
                f"Every rule of the contract ({len(r.rules)})",
                ["Rule", "Section", "Severity", "Override column", "In force", "Source", "Status in this run"],
                [
                    f"<tr><td><strong>{_e(rule.name)}</strong>"
                    + (f'<br><span class="muted">{_e(rule.description)}</span>' if rule.description else "")
                    + f"</td>{_cell(rule.section)}{_cell(rule.severity)}{_cell(rule.override)}"
                    f"{_cell(rule.effective)}<td>{_html_sources(rule.sources)}</td><td>{_badge(status)}</td></tr>"
                    for rule, status in r.rules
                ],
            ))
        else:
            parts.append("<p>The contract has no rules.</p>")
        parts.append("</section>")
    if r.evidence:
        parts += [
            '<section aria-labelledby="evidence">',
            '<h2 id="evidence">Evidence status</h2>',
            _html_table(
                _EVIDENCE_CAPTION,
                ["Evidence status", "Count"],
                [f"<tr>{_cell(status)}<td>{n}</td></tr>" for status, n in r.evidence],
            ),
            "</section>",
        ]
    parts += [
        "</main>",
        f"<footer>Generated by Akad {_e(r.version)}, result format {_e(RESULT_SCHEMA_VERSION)}.</footer>",
        "</body>",
        "</html>",
    ]
    return "\n".join(parts) + "\n"


# ─── Markdown ─────────────────────────────────────────────────────────────────

_MD_SPECIAL = re.compile(r"([\\`*_\[\]|~])")


def _md(value: Any) -> str:
    """*value* as inert Markdown text for a table cell: ``& < >`` become HTML
    entities (no raw HTML reaches a renderer), Markdown punctuation is
    backslash-escaped (no links, images or emphasis), line breaks become
    ``<br>``."""
    text = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MD_SPECIAL.sub(r"\\\1", text)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _md_row(cells: Sequence[Any]) -> str:
    return "| " + " | ".join(_md(c) for c in cells) + " |"


def _md_table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    return [_md_row(columns), "|" + "---|" * len(columns), *(_md_row(r) for r in rows)]


def to_markdown(result: ValidationResult, contract: DataContract | None = None) -> str:
    """The run as one Markdown page (GitHub-flavoured tables). *contract*,
    when given, adds its metadata and the rules section. Every value is
    escaped, so no HTML, link or image in the data reaches a renderer."""
    r = _build(result, contract)
    lines = [
        f"# {_md(r.title)}",
        "",
        f"**Overall status: {_md(r.status)}** · Clauses: {_md(_counts_text(r.counts))}",
        "",
        "## Run",
        "",
        *_md_table(["Field", "Value"], r.run),
    ]
    if r.error:
        lines += ["", "## Run error", "", _md(r.error)]
    lines += ["", "## Clauses", ""]
    if r.clauses:
        lines += _md_table(
            ["#", "Status", "Clause", "Target", "Expected", "Observed", "Message", "Source"],
            [
                [
                    c.number, c.status, c.type, c.target, c.expected, c.observed, c.message,
                    "; ".join(_source_text(s) for s in c.sources),
                ]
                for c in r.clauses
            ],
        )
    else:
        lines.append("No clause was checked.")
    key_sections: list[str] = []
    for c in r.clauses:
        if c.keys:
            columns = _key_columns(c.keys)
            key_sections += [
                "",
                f"### {c.number}. {_md(c.name)}",
                "",
                *_md_table(columns, [[_key_cell(key, col) for col in columns] for key in c.keys]),
            ]
    if key_sections:
        lines += ["", "## Violating keys", *key_sections]
    if r.has_contract:
        lines += ["", "## Rules and sources", ""]
        if r.rules:
            lines += _md_table(
                ["Rule", "Section", "Severity", "Override column", "In force", "Source", "Status in this run"],
                [
                    [
                        rule.name, rule.section, rule.severity, rule.override, rule.effective,
                        "; ".join(_source_text(s) for s in rule.sources), status,
                    ]
                    for rule, status in r.rules
                ],
            )
        else:
            lines.append("The contract has no rules.")
    if r.evidence:
        lines += ["", "## Evidence status", "", _md(_EVIDENCE_CAPTION), "", *_md_table(["Evidence status", "Count"], r.evidence)]
    return "\n".join(lines) + "\n"


# ─── JUnit XML ────────────────────────────────────────────────────────────────

# Characters XML 1.0 cannot hold, even escaped (most control characters).
_XML_INVALID = re.compile("[^\u0009\u000a\u000d -퟿-�\U00010000-\U0010ffff]")


def _x(value: Any) -> str:
    """*value* as text XML 1.0 can hold: invalid characters become U+FFFD.
    ElementTree escapes ``& < > "`` itself."""
    return _XML_INVALID.sub("�", str(value))


def _detail(c: ClauseResult) -> str:
    lines = [f"Expected: {_text(c.expected)}", f"Observed: {_text(c.observed)}"]
    lines += [f"Source: {_source_text(s)}" for s in c.source or []]
    if c.violating_keys:
        lines.append(f"Violating keys ({len(c.violating_keys)}):")
        lines += ["  " + ", ".join(f"{k}={_text(v) if isinstance(v, str) else _json(v)}" for k, v in key.items())
                  for key in c.violating_keys]
    return "\n".join(lines)


def to_junit_xml(result: ValidationResult) -> str:
    """The run as JUnit XML: one ``<testsuite>`` named after the contract and
    one ``<testcase>`` per clause, named ``clause_type(target)``.

    ``FAIL`` is a ``<failure>``, ``ERROR`` an ``<error>``, ``SKIPPED`` a
    ``<skipped>``; any other status (``PASS``, ``WARN``, or one added in a
    later release) passes, with the status and message in ``<system-out>``
    unless it is ``PASS``: a ``WARN`` (a check set to ``on_fail: warn``) is
    not a breach, so it does not fail the build. A run that could not be evaluated (``error_message``)
    gets one more test case, ``run``, with an ``<error>``. Run id, contract,
    dataset, rows and overall status are ``<properties>``.
    """
    from akad import __version__

    counts = Counter(_status(c.status) for c in result.clause_results)
    run_error = bool(result.error_message)
    tests = len(result.clause_results) + int(run_error)
    totals = {
        "tests": str(tests),
        "failures": str(counts["FAIL"]),
        "errors": str(counts["ERROR"] + int(run_error)),
        "skipped": str(counts["SKIPPED"]),
        "time": f"{(result.duration_ms or 0.0) / 1000:.3f}",
    }
    root = ET.Element("testsuites", {"name": "akad", **totals})
    timestamp = result.validated_at
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(dt.UTC).replace(tzinfo=None)
    suite = ET.SubElement(root, "testsuite", {
        "name": _x(result.contract_name),
        **totals,
        "timestamp": timestamp.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    properties = ET.SubElement(suite, "properties")
    for name, value in (
        ("akad.run_id", result.run_id or ""),
        ("akad.contract_name", result.contract_name),
        ("akad.contract_version", result.contract_version),
        ("akad.dataset_location", result.dataset_location),
        ("akad.overall_status", _status(result.overall_status)),
        ("akad.row_count", "" if result.row_count is None else str(result.row_count)),
        ("akad.version", __version__),
    ):
        ET.SubElement(properties, "property", {"name": name, "value": _x(value)})

    classname = _x(f"akad.{result.contract_name}")
    if run_error:
        case = ET.SubElement(suite, "testcase", {"classname": classname, "name": "run", "time": "0"})
        error = ET.SubElement(case, "error", {"message": _x(result.error_message), "type": "ERROR"})
        error.text = _x(result.error_message)
    for c in result.clause_results:
        status = _status(c.status)
        name = f"{c.clause_type}({c.clause_target})" if c.clause_target else c.clause_type
        case = ET.SubElement(suite, "testcase", {"classname": classname, "name": _x(name), "time": "0"})
        if status in ("FAIL", "ERROR"):
            element = ET.SubElement(case, "failure" if status == "FAIL" else "error", {
                "message": _x(c.message or f"{name}: {status}"), "type": status,
            })
            element.text = _x(_detail(c))
        elif status == "SKIPPED":
            ET.SubElement(case, "skipped", {"message": _x(c.message or f"{name}: skipped")})
        elif status != "PASS":
            out = ET.SubElement(case, "system-out")
            out.text = _x(f"Status {status}: {c.message}\n{_detail(c)}" if c.message else f"Status {status}\n{_detail(c)}")
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


# ─── files ────────────────────────────────────────────────────────────────────

def render_report(result: ValidationResult, fmt: ReportFormat | str, contract: DataContract | None = None) -> str:
    """*result* as a report in *fmt* (``html`` or ``md``)."""
    fmt = ReportFormat(fmt)
    return to_html(result, contract) if fmt == ReportFormat.html else to_markdown(result, contract)


def write_report(
    result: ValidationResult,
    path: str | Path,
    fmt: ReportFormat | str | None = None,
    contract: DataContract | None = None,
) -> str | Path:
    """Write the report of *result* to *path*, in *fmt* or, when it is None,
    the format of the file extension (:func:`format_for_path`). *path* may be
    a URI string such as ``s3://bucket/evidence.html`` (:mod:`akad.outputs`).
    Returns it: a ``Path``, or the string of a URI."""
    outputs.check_target(path)
    outputs.write_text(path, render_report(result, fmt or format_for_path(path), contract))
    return path if outputs.is_uri(path) else Path(path)


_SAFE_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def result_file_name(result: ValidationResult) -> str:
    """``<run_id>.json``, or ``result.json`` when the result has no run id
    (or one that is not a plain file name)."""
    run_id = result.run_id or ""
    return f"{run_id}.json" if _SAFE_RUN_ID.fullmatch(run_id) else "result.json"


def write_results_dir(
    result: ValidationResult,
    directory: str | Path,
    *,
    contract: DataContract | None = None,
    report_format: ReportFormat | str | None = None,
) -> list[str | Path]:
    """Write ``<run_id>.json`` (:meth:`ValidationResult.to_dict`), ``junit.xml``
    and, if *report_format* is given, ``report.html`` or ``report.md`` into
    *directory*, creating it. Returns the paths written. Existing files of
    the same name are replaced. *directory* may be a URI string such as
    ``s3://bucket/results``."""
    outputs.check_target(directory)
    files = {
        result_file_name(result): json.dumps(result.to_dict(), indent=2) + "\n",
        JUNIT_FILE: to_junit_xml(result),
    }
    if report_format is not None:
        fmt = ReportFormat(report_format)
        files[f"report.{fmt.value}"] = render_report(result, fmt, contract)
    with outputs.writing_directory(directory) as folder:
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
    return [outputs.join(directory, name) for name in files]
