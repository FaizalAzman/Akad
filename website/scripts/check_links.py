"""Fail if a link between docs pages points at a page or #anchor that the
built site does not have. Run after `next build`:

    python website/scripts/check_links.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

SITE = Path(__file__).resolve().parents[1]
DOCS = SITE / "content" / "docs"
OUT = SITE / "out" / "docs"
LINK = re.compile(r"\]\(\./([a-z0-9-]+)\.mdx(?:#([\w-]+))?\)")


def page_html(slug: str) -> Path:
    return OUT / ("index.html" if slug == "index" else f"{slug}/index.html")


def main() -> int:
    if not OUT.exists():
        print("website/out is missing: run `npm run build` first", file=sys.stderr)
        return 2
    ids: dict[str, set[str]] = {}
    broken = []
    for mdx in sorted(DOCS.glob("*.mdx")):
        for slug, anchor in LINK.findall(mdx.read_text(encoding="utf-8")):
            html = page_html(slug)
            if not html.exists():
                broken.append(f"{mdx.name}: ./{slug}.mdx (no such page)")
                continue
            if anchor:
                if slug not in ids:
                    ids[slug] = set(re.findall(r'id="([^"]+)"', html.read_text(encoding="utf-8")))
                if anchor not in ids[slug]:
                    broken.append(f"{mdx.name}: ./{slug}.mdx#{anchor} (no such heading)")
    for line in broken:
        print(f"broken link  {line}", file=sys.stderr)
    print(f"checked docs links: {len(broken)} broken")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
