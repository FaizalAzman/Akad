"""Print the CHANGELOG.md section of one version, for release notes.

    python .github/scripts/changelog_section.py 3.0.1 [CHANGELOG.md]

Exits 1 if the version has no section, so a release without a changelog
entry fails instead of publishing empty notes.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

HEADING = re.compile(r"^## \[(?P<version>[^\]]+)\]", re.MULTILINE)


def section(text: str, version: str) -> str | None:
    matches = list(HEADING.finditer(text))
    for i, m in enumerate(matches):
        if m.group("version") == version:
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            body = text[m.end():end]
            # Drop the rest of the heading line (" - 2026-12-13").
            return body.split("\n", 1)[1].strip() if "\n" in body else ""
    return None


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[2] if len(argv) == 3 else "CHANGELOG.md")
    notes = section(path.read_text(encoding="utf-8"), argv[1])
    if not notes:
        print(f"No CHANGELOG section for {argv[1]}", file=sys.stderr)
        return 1
    print(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
