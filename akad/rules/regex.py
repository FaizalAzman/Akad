"""Regular expressions in contracts: one dialect (RE2), checked when the contract loads.

A contract uses regular expressions in two places: the ``pattern`` of a
``quality`` entry, and ``matches(x, 'regex')`` in ``business_rules`` and the
SQL rule sections. Every one of them is read as RE2 syntax and matched as a
*full* match (the whole value must match, as ``re.fullmatch``):

- ``business_rules`` and ``quality`` checks run ``pyarrow.compute``, whose
  regular expressions are RE2;
- the SQL rule sections run DuckDB's ``regexp_full_match``, which is RE2 too.

RE2 runs in time linear in the length of the text, so no pattern can make a
check backtrack catastrophically (Python's :mod:`re` is never used on data).
RE2 has no look-around (``(?=...)``, ``(?<=...)``) and no backreferences
(``\\1``); a pattern that uses them is refused when the contract loads. The
defaults are RE2's: case-sensitive, ``.`` does not match a newline, ``^`` and
``$`` match at the start and end of the text only. Inline flags change them
(``(?i)abc``, ``(?s)a.b``). ``\\w``, ``\\d`` and ``\\s`` are ASCII classes in
RE2; use ``\\pL`` (any letter) or ``\\p{Han}`` for other scripts.
"""
from __future__ import annotations

import pyarrow as pa
import pyarrow.compute as pc

#: The longest pattern accepted, in characters.
MAX_PATTERN_LENGTH = 1_000


class PatternError(ValueError):
    """A pattern is not a valid RE2 regular expression, or is too long."""


def full_match_pattern(pattern: str) -> str:
    """*pattern* anchored so that a search matches the whole text only."""
    return rf"\A(?:{pattern})\z"


def check_pattern(pattern: str) -> str:
    """Check that *pattern* compiles as an RE2 regular expression and return it.

    Raises :class:`PatternError` naming the problem. The pattern is compiled
    both as written (as DuckDB's ``regexp_full_match`` compiles it) and
    anchored (as :func:`full_match` runs it), so a pattern such as ``a)(b``,
    which only compiles inside the anchoring group, is refused too.
    """
    if not isinstance(pattern, str):
        raise PatternError(f"a pattern must be a string, got {type(pattern).__name__}")
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise PatternError(
            f"the pattern is {len(pattern)} characters long; the limit is {MAX_PATTERN_LENGTH}"
        )
    if "\x00" in pattern:
        raise PatternError(r"the pattern contains a NUL character; write \x00 instead")
    probe = pa.array([""], pa.string())
    for text in (pattern, full_match_pattern(pattern)):
        try:
            pc.match_substring_regex(probe, text)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
            detail = str(exc).removeprefix("Invalid regular expression: ")
            raise PatternError(
                f"{pattern!r} is not a valid RE2 regular expression ({detail}). Akad uses RE2 syntax: "
                "no look-around such as (?=...) and no backreferences such as \\1"
            ) from exc
    return pattern


def full_match(values: pa.Array | pa.ChunkedArray, pattern: str) -> pa.Array | pa.ChunkedArray:
    """True where the whole text matches *pattern*, NULL where the text is NULL."""
    return pc.match_substring_regex(values, full_match_pattern(pattern))
