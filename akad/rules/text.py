"""The text functions of the rule expression languages.

``business_rules`` (evaluated with ``pyarrow.compute``) and the SQL rule
sections (compiled for DuckDB) share these functions, with the same results:

========================  ============================================================
``matches(x, 'regex')``   True if the whole of ``x`` matches the RE2 pattern
                          (see :mod:`akad.rules.regex`); write ``'.*abc.*'`` to search
``length(x)``             the number of characters (Unicode code points, not bytes)
``lower(x)``              ``x`` in lower case (per character, Unicode)
``upper(x)``              ``x`` in upper case (per character, Unicode)
``trim(x)``               ``x`` without leading and trailing ASCII whitespace
                          (space, tab, newline, carriage return, vertical tab, form feed)
``starts_with(x, 'p')``   True if ``x`` begins with ``p``
``ends_with(x, 's')``     True if ``x`` ends with ``s``
========================  ============================================================

``x`` is any text expression. The second argument of ``matches``,
``starts_with`` and ``ends_with`` is a string literal; a pattern is checked
when the contract loads. Every function gives NULL when ``x`` is NULL, so an
assertion over a NULL value is a violation, as everywhere in the rule
languages. Applied to a value that is not text, a function is an error.
"""
from __future__ import annotations

import ast

from akad.rules.regex import check_pattern

#: The characters ``trim`` removes from both ends.
TRIM_CHARACTERS = " \t\n\r\x0b\x0c"

#: Function name -> number of arguments.
TEXT_FUNCTIONS: dict[str, int] = {
    "matches": 2, "length": 1, "lower": 1, "upper": 1, "trim": 1, "starts_with": 2, "ends_with": 2,
}

#: The functions whose result is a truth value.
TEXT_PREDICATES = frozenset({"matches", "starts_with", "ends_with"})

#: The functions whose result is text.
TEXT_RESULTS = frozenset({"lower", "upper", "trim"})


def check_text_call(name: str, args: list[ast.expr]) -> str | None:
    """Check the arguments of a call to the text function *name* (without
    looking at the first one) and return its string literal, if it takes one.

    Raises ``ValueError`` with a message for the rule author.
    """
    wanted = TEXT_FUNCTIONS[name]
    if len(args) != wanted:
        raise ValueError(f"{name}() takes {wanted} argument(s), got {len(args)}")
    if wanted == 1:
        return None
    second = args[1]
    if not (isinstance(second, ast.Constant) and isinstance(second.value, str)):
        what = "pattern" if name == "matches" else "prefix" if name == "starts_with" else "suffix"
        raise ValueError(f"{name}() needs its {what} written as a string, for example {name}(code, 'AB')")
    if name == "matches":
        check_pattern(second.value)
    return second.value
