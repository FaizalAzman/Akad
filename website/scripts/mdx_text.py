"""Turn CommonMark/MkDocs Markdown into MDX that compiles.

MDX reads `{`, `}` and `<` as JSX, so outside code they are escaped. Fenced
code blocks and inline code spans are left exactly as they are.
"""
from __future__ import annotations

import re

_FENCE = re.compile(r"^(```|~~~)")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1")
_AUTOLINK = re.compile(r"<(https?://[^>\s]+)>")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _escape_text(text: str) -> str:
    text = _COMMENT.sub("", text)
    text = _AUTOLINK.sub(r"[\1](\1)", text)
    return text.replace("{", "\\{").replace("}", "\\}").replace("<", "&lt;")


def _escape_line(line: str) -> str:
    out, pos = [], 0
    for m in _INLINE_CODE.finditer(line):
        out.append(_escape_text(line[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_escape_text(line[pos:]))
    return "".join(out)


def escape_markdown(markdown: str) -> str:
    """Escape everything outside fenced code blocks and inline code."""
    lines, in_fence, fence = [], False, ""
    for line in markdown.split("\n"):
        stripped = line.lstrip()
        m = _FENCE.match(stripped)
        if m and (not in_fence or stripped.startswith(fence)):
            in_fence, fence = (not in_fence), m.group(1)
            lines.append(line)
        elif in_fence:
            lines.append(line)
        else:
            lines.append(_escape_line(line))
    return "\n".join(lines)


def frontmatter(title: str, description: str | None = None) -> str:
    def quote(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    lines = ["---", f"title: {quote(title)}"]
    if description:
        lines.append(f"description: {quote(description)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"
