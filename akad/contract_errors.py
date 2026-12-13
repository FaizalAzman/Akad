"""Readable contract load errors.

:func:`format_validation_error` turns a pydantic ``ValidationError`` into one
line per problem, ``<key path>: <what is wrong>``, such as::

    schema.columns[2].type: expected one of string, integer, long, ...; got 'strng'

:func:`find_unknown_keys` lists the keys of a contract that its model does
not define, each with its full key path. :func:`akad.load_contract` uses both
and prefixes every line with the contract path.
"""
from __future__ import annotations

import datetime as dt
import difflib
import re
import types
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails

from akad.models.contract import _SEMVER_RE, _ContractModel

# What a contract value should be, for pydantic's type error codes.
_EXPECTED = {
    "string_type": "a string",
    "int_type": "an integer",
    "int_parsing": "an integer",
    "int_from_float": "a whole number",
    "float_type": "a number",
    "float_parsing": "a number",
    "bool_type": "a boolean (true or false)",
    "bool_parsing": "a boolean (true or false)",
    "dict_type": "a mapping (key: value pairs)",
    "model_type": "a mapping (key: value pairs)",
    "model_attributes_type": "a mapping (key: value pairs)",
    "list_type": "a list",
    "date_type": "a date (YYYY-MM-DD)",
    "date_parsing": "a date (YYYY-MM-DD)",
    "date_from_datetime_parsing": "a date (YYYY-MM-DD)",
    "date_from_datetime_inexact": "a date (YYYY-MM-DD)",
}

# Hints for required top-level keys.
_MISSING_HINTS: dict[tuple[str | int, ...], str] = {
    ("apiVersion",): "use apiVersion: datacontract/v1",
    ("kind",): "use kind: DataContract",
}

# Location parts pydantic adds for the members of a union (e.g. `str | int`)
# or for dict keys; they are not contract keys.
_UNION_TAGS = frozenset({"str", "int", "float", "bool", "none", "decimal", "date", "datetime", "[key]"})


def format_loc(loc: Sequence[str | int]) -> str:
    """``("schema", "columns", 2, "type")`` -> ``schema.columns[2].type``."""
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        elif part in _UNION_TAGS or "[" in part:
            continue
        else:
            out += f".{part}" if out else str(part)
    return out


def describe_value(value: Any) -> str:
    """A short description of a value read from YAML, for "got ..."."""
    if value is None:
        return "an empty value"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return "a mapping"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _options(expected: str) -> list[str]:
    """``"'warn' or 'fail'"`` -> ``["warn", "fail"]``."""
    return re.findall(r"'([^']*)'", expected) or [expected]


def _describe_one(err: ErrorDetails) -> str:
    kind = err["type"]
    ctx = err.get("ctx") or {}
    got = describe_value(err.get("input"))
    if kind == "missing":
        hint = _MISSING_HINTS.get(tuple(err["loc"]))
        return f"required key is missing; {hint}" if hint else "required key is missing"
    if kind in ("enum", "literal_error"):
        options = _options(str(ctx.get("expected", "")))
        if len(options) == 1:
            return f"expected {options[0]}; got {got}"
        return f"expected one of {', '.join(options)}; got {got}"
    if kind == "string_pattern_mismatch":
        if ctx.get("pattern") == _SEMVER_RE:
            return f"expected a semantic version such as 1.0.0 (MAJOR.MINOR.PATCH); got {got}"
        return f"does not have the expected format; got {got}"
    if kind in ("value_error", "assertion_error") and "error" in ctx:
        return str(ctx["error"])
    if kind in _EXPECTED:
        return f"expected {_EXPECTED[kind]}; got {got}"
    msg = err["msg"]
    if msg.startswith("Input should be "):
        return f"expected {msg.removeprefix('Input should be ')}; got {got}"
    return msg


def _describe(errors: list[ErrorDetails]) -> str:
    # A value that fits no member of a union (`str | int | float | bool`)
    # gets one type error per member: report them as one.
    if len(errors) > 1 and all(e["type"] in _EXPECTED for e in errors):
        expected = list(dict.fromkeys(_EXPECTED[e["type"]].split(" (")[0] for e in errors))
        joined = ", ".join(expected[:-1]) + f" or {expected[-1]}"
        return f"expected {joined}; got {describe_value(errors[0].get('input'))}"
    return "; ".join(dict.fromkeys(_describe_one(e) for e in errors))


def format_validation_error(exc: ValidationError) -> list[str]:
    """One line per problem in *exc*: ``<key path>: <what is wrong>``, or just
    the message for a problem with the whole contract. No pydantic URLs and
    no regular expressions."""
    groups: dict[str, list[ErrorDetails]] = {}
    for err in exc.errors(include_url=False):
        groups.setdefault(format_loc(err["loc"]), []).append(err)
    return [f"{loc}: {_describe(errs)}" if loc else _describe(errs) for loc, errs in groups.items()]


@dataclass(frozen=True)
class UnknownKey:
    """A key a contract section does not define."""

    loc: tuple[str | int, ...]   # where the key is, ending with the key itself
    expected: tuple[str, ...]    # the keys the section accepts

    @property
    def key(self) -> str:
        return str(self.loc[-1])

    @property
    def path(self) -> str:
        return format_loc(self.loc)

    def hint(self) -> str:
        close = difflib.get_close_matches(self.key, self.expected, n=1)
        if close:
            return f"did you mean {close[0]!r}?"
        return f"expected one of: {', '.join(self.expected)}"

    def error_line(self) -> str:
        return f"{self.path}: unknown key; {self.hint()}"

    def warning_line(self) -> str:
        return f"{self.path}: unknown key is ignored, so any rule it declares is not enforced; {self.hint()}"


def find_unknown_keys(model: type[BaseModel], data: Any, loc: tuple[str | int, ...] = ()) -> list[UnknownKey]:
    """Every key in *data* that *model* (a contract section) does not define,
    nested sections included, in document order."""
    if not (isinstance(data, dict) and issubclass(model, _ContractModel)):
        return []
    data = model._normalise_keys(data)
    unknown = set(model._unknown_keys(data))
    fields = {(f.alias or name): f for name, f in model.model_fields.items()}
    fields.update(model.model_fields)
    found: list[UnknownKey] = []
    for key, value in data.items():
        if str(key) in unknown:
            found.append(UnknownKey((*loc, str(key)), tuple(model._expected_keys())))
        elif key in fields:
            found += _walk(fields[key].annotation, value, (*loc, key))
    return found


def _walk(annotation: Any, value: Any, loc: tuple[str | int, ...]) -> list[UnknownKey]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return find_unknown_keys(annotation, value, loc)
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is list and isinstance(value, list) and args:
        return [u for i, item in enumerate(value) for u in _walk(args[0], item, (*loc, i))]
    if origin is dict and isinstance(value, dict) and len(args) == 2:
        return [u for k, item in value.items() for u in _walk(args[1], item, (*loc, str(k)))]
    if origin in (Union, types.UnionType):
        # Contract unions are `X | None`: walk the first member that is not None.
        for arg in args:
            if arg is not type(None):
                return _walk(arg, value, loc)
    return []
