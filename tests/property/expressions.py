"""Random, well-typed rule expressions with an independent Python oracle.

The schema is fixed and small: ``x`` (integer), ``y`` (float), ``s`` (text)
and ``f`` (boolean), any of them NULL. Every generated expression carries its
text and an oracle: a plain Python function that evaluates the expression on
one row with SQL's three-valued logic (``None`` is NULL). The oracle knows
nothing about Akad, pandas or DuckDB; the property tests compare both
evaluators against it, or against each other.

Two grammars:

- ``rich=True``: everything ``row_rules`` accept (qualified names ``t.x``,
  ``col('t', 'x')``, ``min``, ``max``, ``round``);
- ``rich=False``: the part ``business_rules`` and ``row_rules`` share.

Numbers are small integers and multiples of 0.25 so that every value and
every sum or product is exact in binary floating point: the oracle and the
SQL engine then agree on the last bit, and a difference is a real one.
"""
from __future__ import annotations

import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from hypothesis import strategies as st

Row = Mapping[str, Any]
COLUMNS = {"x": "num", "y": "num", "s": "str", "f": "bool"}

# Characters for text values and literals: quotes, a backslash, a NUL, a
# space and non-ASCII letters, so escaping is exercised on every example.
TEXT_ALPHABET = "AB'\"\\ \x00é中"


@dataclass(frozen=True)
class Tol:
    """The oracle's copy of a rule tolerance."""

    abs: float = 0.0
    round: int | None = None


@dataclass(frozen=True)
class Expr:
    text: str
    kind: str                                         # "num", "str" or "bool"
    fn: Callable[[Row, Tol | None], Any]              # the oracle

    def __call__(self, row: Row, tol: Tol | None = None) -> Any:
        return self.fn(row, tol)

    def __repr__(self) -> str:
        return f"Expr({self.text!r})"


# ─── the oracle's building blocks ────────────────────────────────────────────

def sql_round(value: Any, places: int) -> Any:
    """``ROUND(value, places)`` as DuckDB computes it: integers unchanged,
    otherwise half away from zero on ``value * 10**places``."""
    if value is None or isinstance(value, int):
        return value
    scale = 10.0 ** places
    scaled = Decimal(value * scale).to_integral_value(rounding=ROUND_HALF_UP)
    return float(scaled) / scale


def _arith(op: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    def apply(a: Any, b: Any) -> Any:
        return None if a is None or b is None else op(a, b)
    return apply


def _divide(a: Any, b: Any) -> Any:
    # Division by zero is NULL in both evaluators.
    if a is None or b is None or b == 0:
        return None
    return a / b


_ARITH = {"+": _arith(operator.add), "-": _arith(operator.sub), "*": _arith(operator.mul), "/": _divide}
_COMPARE = {
    "==": operator.eq, "!=": operator.ne, "<": operator.lt,
    "<=": operator.le, ">": operator.gt, ">=": operator.ge,
}


def compare(op: str, a: Any, b: Any, tol: Tol | None, numeric: bool) -> bool | None:
    """One comparison, with the rule's tolerance when both sides are numbers."""
    if a is None or b is None:
        return None
    if tol is not None and numeric:
        if tol.round is not None:
            a, b = sql_round(a, tol.round), sql_round(b, tol.round)
        slack = float(tol.abs)
        if slack > 0:
            if op == "==":
                return abs(a - b) <= slack
            if op == "!=":
                return abs(a - b) > slack
            if op == "<=":
                return a <= b + slack
            if op == ">=":
                return a >= b - slack
    return bool(_COMPARE[op](a, b))


def kleene_and(values: list[bool | None]) -> bool | None:
    if any(v is False for v in values):
        return False
    return None if any(v is None for v in values) else True


def kleene_or(values: list[bool | None]) -> bool | None:
    if any(v is True for v in values):
        return True
    return None if any(v is None for v in values) else False


def kleene_not(value: bool | None) -> bool | None:
    return None if value is None else not value


def coalesce(values: list[Any]) -> Any:
    return next((v for v in values if v is not None), None)


# ─── literals ────────────────────────────────────────────────────────────────

def _const(text: str, kind: str, value: Any) -> Expr:
    return Expr(text, kind, lambda _row, _tol: value)


small_ints = st.integers(-5, 5)
quarters = st.integers(-20, 20).map(lambda k: k / 4)
numbers = st.one_of(small_ints, quarters)
texts = st.text(alphabet=TEXT_ALPHABET, max_size=3)


def _number_text(value: float | int) -> str:
    return repr(value)


num_literals = numbers.map(lambda v: _const(_number_text(v), "num", v))
# repr() writes a Python string literal that parses back to exactly the value,
# whatever quotes, backslashes or NULs it holds.
str_literals = texts.map(lambda v: _const(repr(v), "str", v))
bool_literals = st.booleans().map(lambda v: _const(repr(v), "bool", v))


# ─── the grammar ─────────────────────────────────────────────────────────────

def _neg(value: Any) -> Any:
    return None if value is None else -value


def _binary(op: str, a: Expr, b: Expr) -> Expr:
    fn = _ARITH[op]
    return Expr(f"({a.text} {op} {b.text})", "num", lambda row, tol: fn(a(row, tol), b(row, tol)))


def _coalesce(args: list[Expr]) -> Expr:
    text = f"coalesce({', '.join(a.text for a in args)})"
    return Expr(text, args[0].kind, lambda row, tol: coalesce([a(row, tol) for a in args]))


def _min_max(name: str, args: list[Expr]) -> Expr:
    pick = min if name == "min" else max

    def fn(row: Row, tol: Tol | None) -> Any:
        values = [a(row, tol) for a in args]
        return None if any(v is None for v in values) else pick(values)

    return Expr(f"{name}({', '.join(a.text for a in args)})", args[0].kind, fn)


def _round(a: Expr, places: int) -> Expr:
    return Expr(f"round({a.text}, {places})", "num", lambda row, tol: sql_round(a(row, tol), places))


def _comparison(op: str, a: Expr, b: Expr, numeric: bool) -> Expr:
    return Expr(
        f"({a.text} {op} {b.text})", "bool",
        lambda row, tol: compare(op, a(row, tol), b(row, tol), tol, numeric),
    )


def _chain(op1: str, op2: str, a: Expr, b: Expr, c: Expr) -> Expr:
    def fn(row: Row, tol: Tol | None) -> bool | None:
        va, vb, vc = a(row, tol), b(row, tol), c(row, tol)
        return kleene_and([compare(op1, va, vb, tol, True), compare(op2, vb, vc, tol, True)])

    return Expr(f"({a.text} {op1} {b.text} {op2} {c.text})", "bool", fn)


def _membership(a: Expr, items: list[Expr], negate: bool) -> Expr:
    values = [i({}, None) for i in items]
    keyword = "not in" if negate else "in"

    def fn(row: Row, tol: Tol | None) -> bool | None:
        value = a(row, tol)
        if value is None:
            return None
        found = value in values
        return not found if negate else found

    return Expr(f"({a.text} {keyword} ({', '.join(i.text for i in items)},))", "bool", fn)


# ─── text functions (#57) ────────────────────────────────────────────────────

# akad.rules.text.TRIM_CHARACTERS, written out: the oracle knows nothing about Akad.
_TRIM = " \t\n\r\x0b\x0c"

# Patterns that mean the same in RE2 and Python's re (no \w, \d or \s, whose
# classes differ), so the oracle can use re.fullmatch.
PATTERNS = ["A.*", "[AB]+", ".", "", ".*é.*", "(A|B)?中", "[^A]*", " *A", r"\x00?A", "(?i)a.?", "[é中]{1,2}"]

_TEXT_MAP = {"lower": str.lower, "upper": str.upper, "trim": lambda v: v.strip(_TRIM)}


def _text_map(name: str, a: Expr) -> Expr:
    fn = _TEXT_MAP[name]

    def apply(row: Row, tol: Tol | None) -> Any:
        value = a(row, tol)
        return None if value is None else fn(value)

    return Expr(f"{name}({a.text})", "str", apply)


def _length(a: Expr) -> Expr:
    def apply(row: Row, tol: Tol | None) -> Any:
        value = a(row, tol)
        return None if value is None else len(value)

    return Expr(f"length({a.text})", "num", apply)


def _text_predicate(name: str, a: Expr, argument: str) -> Expr:
    tests: dict[str, Callable[[str], bool]] = {
        "matches": lambda v: re.fullmatch(argument, v) is not None,
        "starts_with": lambda v: v.startswith(argument),
        "ends_with": lambda v: v.endswith(argument),
    }
    test = tests[name]

    def apply(row: Row, tol: Tol | None) -> bool | None:
        value = a(row, tol)
        return None if value is None else test(value)

    return Expr(f"{name}({a.text}, {argument!r})", "bool", apply)


def _null_test(name: str, a: Expr) -> Expr:
    def fn(row: Row, tol: Tol | None) -> bool:
        missing = a(row, tol) is None
        return missing if name == "isnull" else not missing

    return Expr(f"{name}({a.text})", "bool", fn)


def _not(a: Expr) -> Expr:
    return Expr(f"(not {a.text})", "bool", lambda row, tol: kleene_not(a(row, tol)))


def _logic(op: str, args: list[Expr]) -> Expr:
    combine = kleene_and if op == "and" else kleene_or
    return Expr(
        "(" + f" {op} ".join(a.text for a in args) + ")", "bool",
        lambda row, tol: combine([a(row, tol) for a in args]),
    )


class Grammar:
    """Hypothesis strategies for expressions of each kind, up to a depth.

    The strategies are composite, so a failing example shrinks towards
    leaves (the first choice at every node) and Hypothesis prints short
    strategy names.
    """

    def __init__(self, *, rich: bool) -> None:
        self.rich = rich

    def column(self, draw: st.DrawFn, name: str) -> Expr:
        spellings = [name, f"col('{name}')"]
        if self.rich:
            spellings += [f"t.{name}", f"col('t', '{name}')"]
        return Expr(draw(st.sampled_from(spellings)), COLUMNS[name], lambda row, _tol: row[name])

    def condition(self, depth: int = 3) -> st.SearchStrategy[Expr]:
        return self._bool(depth)

    def numbers(self, depth: int) -> st.SearchStrategy[Expr]:
        return self._num(depth)

    @st.composite
    def _num(draw: st.DrawFn, self: Grammar, depth: int) -> Expr:  # noqa: N805
        # arithmetic is listed three times: it is where the evaluators differ most
        choices = ["leaf"] if depth <= 0 else ["leaf", "arith", "arith", "arith", "neg", "coalesce", "length"]
        if depth > 0 and self.rich:
            choices += ["min_max", "round"]
        choice = draw(st.sampled_from(choices))
        if choice == "leaf":
            which = draw(st.sampled_from(["x", "y", "literal"]))
            return draw(num_literals) if which == "literal" else self.column(draw, which)
        if choice == "length":
            return _length(draw(self._str(depth - 1)))
        sub = self._num(depth - 1)
        if choice == "arith":
            return _binary(draw(st.sampled_from(sorted(_ARITH))), draw(sub), draw(sub))
        if choice == "neg":
            a = draw(sub)
            return Expr(f"(-{a.text})", "num", lambda row, tol: _neg(a(row, tol)))
        if choice == "coalesce":
            return _coalesce(draw(st.lists(sub, min_size=2, max_size=3)))
        if choice == "min_max":
            return _min_max(draw(st.sampled_from(["min", "max"])), draw(st.lists(sub, min_size=2, max_size=3)))
        return _round(draw(sub), draw(st.integers(0, 3)))

    @st.composite
    def _str(draw: st.DrawFn, self: Grammar, depth: int) -> Expr:  # noqa: N805
        choices = ["leaf"] if depth <= 0 else ["leaf", "coalesce", "text_map"] + (["min_max"] if self.rich else [])
        choice = draw(st.sampled_from(choices))
        if choice == "leaf":
            return draw(str_literals) if draw(st.booleans()) else self.column(draw, "s")
        sub = self._str(depth - 1)
        if choice == "text_map":
            return _text_map(draw(st.sampled_from(sorted(_TEXT_MAP))), draw(sub))
        if choice == "coalesce":
            return _coalesce(draw(st.lists(sub, min_size=2, max_size=3)))
        return _min_max(draw(st.sampled_from(["min", "max"])), draw(st.lists(sub, min_size=2, max_size=2)))

    @st.composite
    def _bool(draw: st.DrawFn, self: Grammar, depth: int) -> Expr:  # noqa: N805, C901 - one branch per rule
        choices = [
            "leaf", "compare_num", "compare_num", "compare_num", "chain", "in_num",
            "compare_str", "in_str", "null_test", "text_predicate",
        ]
        if depth > 0:
            choices += ["not", "logic", "logic", "eq_bool"]
        choice = draw(st.sampled_from(choices))
        num = self._num(max(depth - 1, 1))
        text = self._str(max(depth - 1, 0))
        ops = st.sampled_from(sorted(_COMPARE))
        if choice == "leaf":
            return draw(bool_literals) if draw(st.booleans()) else self.column(draw, "f")
        if choice == "compare_num":
            return _comparison(draw(ops), draw(num), draw(num), True)
        if choice == "chain":
            return _chain(draw(ops), draw(ops), draw(num), draw(num), draw(num))
        if choice == "in_num":
            return _membership(draw(num), draw(st.lists(num_literals, min_size=1, max_size=3)), draw(st.booleans()))
        if choice == "compare_str":
            return _comparison(draw(ops), draw(text), draw(text), False)
        if choice == "in_str":
            return _membership(draw(text), draw(st.lists(str_literals, min_size=1, max_size=3)), draw(st.booleans()))
        if choice == "text_predicate":
            name = draw(st.sampled_from(["matches", "starts_with", "ends_with"]))
            argument = draw(st.sampled_from(PATTERNS)) if name == "matches" else draw(texts)
            return _text_predicate(name, draw(text), argument)
        if choice == "null_test":
            kind = draw(st.sampled_from(["num", "str", "bool"]))
            operand = draw(num) if kind == "num" else draw(text) if kind == "str" else self.column(draw, "f")
            return _null_test(draw(st.sampled_from(["isnull", "notnull"])), operand)
        sub = self._bool(depth - 1)
        if choice == "not":
            return _not(draw(sub))
        if choice == "logic":
            return _logic(draw(st.sampled_from(["and", "or"])), draw(st.lists(sub, min_size=2, max_size=3)))
        return _comparison(draw(st.sampled_from(["==", "!="])), draw(sub), draw(bool_literals), False)


# ─── data ────────────────────────────────────────────────────────────────────

def _maybe(values: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    return st.one_of(st.none(), values)


row_values = st.fixed_dictionaries({
    "x": _maybe(small_ints),
    "y": _maybe(quarters),
    "s": _maybe(texts),
    "f": _maybe(st.booleans()),
})

rows = st.lists(row_values, min_size=1, max_size=25)

tolerances = st.one_of(
    st.none(),
    st.builds(Tol, abs=st.sampled_from([0.0, 0.25, 0.5]), round=st.sampled_from([None, 0, 1, 2])),
)
