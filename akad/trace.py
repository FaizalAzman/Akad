"""The trace matrix of a contract: which clause each rule enforces.

`akad trace` (see akad.cli) writes it as CSV or Markdown. One line per
(source clause, rule); a rule without a source gets one line with the status
``NO-SOURCE``, so gaps in traceability are visible. ``severity`` is the rule's
row-level severity (``soft`` rules allow overrides); ``on_fail`` says whether
a violation is a breach (``fail``) or a warning (``warn``).
"""
from __future__ import annotations

import csv
import io

from akad.models.contract import DataContract

# on_fail (3.4.0) is last, so the columns before it keep their positions.
COLUMNS = [
    "clause", "doc", "ref", "status", "rule", "rule_type", "severity", "effective_from", "effective_to", "on_fail",
]
NO_SOURCE = "NO-SOURCE"


def trace_rows(contract: DataContract) -> list[dict[str, str]]:
    """Clause -> rule lines, sorted by clause then rule name."""
    rows: list[dict[str, str]] = []
    for section, rule in contract.all_rules:
        common = {
            "rule":           rule.name,
            "rule_type":      section.removesuffix("_rules"),
            "severity":       rule.severity,
            "effective_from": rule.effective_from.isoformat() if rule.effective_from else "",
            "effective_to":   rule.effective_to.isoformat() if rule.effective_to else "",
            "on_fail":        rule.on_fail,
        }
        if not rule.sources:
            rows.append({"clause": "", "doc": "", "ref": "", "status": NO_SOURCE, **common})
        rows.extend(
            {"clause": s.clause or "", "doc": s.doc, "ref": s.ref or "", "status": s.status.value, **common}
            for s in rule.sources
        )
    return sorted(rows, key=lambda r: (r["clause"] == "", r["clause"], r["rule"]))


# A spreadsheet runs a cell starting with one of these as a formula.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value: str) -> str:
    """*value* with a leading ``'`` if a spreadsheet would read it as a formula."""
    return "'" + value if value.startswith(_FORMULA_PREFIXES) else value


def to_csv(rows: list[dict[str, str]]) -> str:
    """The rows as CSV. A cell starting with ``= + - @``, a tab or a carriage
    return gets a leading ``'``, so a spreadsheet shows it as text instead of
    running it as a formula (rule names and source fields come from the contract)."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows({k: _csv_cell(v) for k, v in row.items()} for row in rows)
    return buffer.getvalue()


def to_markdown(rows: list[dict[str, str]]) -> str:
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    lines += ["| " + " | ".join(r[c].replace("|", "\\|") for c in COLUMNS) + " |" for r in rows]
    return "\n".join(lines) + "\n"
