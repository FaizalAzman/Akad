"""The trace matrix of a contract: which clause each rule enforces.

`akad trace` (see akad.cli) writes it as CSV or Markdown. One line per
(source clause, rule); a rule without a source gets one line with the status
``NO-SOURCE``, so gaps in traceability are visible.
"""
from __future__ import annotations

import csv
import io

from akad.models.contract import DataContract

COLUMNS = ["clause", "doc", "ref", "status", "rule", "rule_type", "severity", "effective_from", "effective_to"]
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
        }
        if not rule.sources:
            rows.append({"clause": "", "doc": "", "ref": "", "status": NO_SOURCE, **common})
        rows.extend(
            {"clause": s.clause or "", "doc": s.doc, "ref": s.ref or "", "status": s.status.value, **common}
            for s in rule.sources
        )
    return sorted(rows, key=lambda r: (r["clause"] == "", r["clause"], r["rule"]))


def to_csv(rows: list[dict[str, str]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def to_markdown(rows: list[dict[str, str]]) -> str:
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    lines += ["| " + " | ".join(r[c].replace("|", "\\|") for c in COLUMNS) + " |" for r in rows]
    return "\n".join(lines) + "\n"
