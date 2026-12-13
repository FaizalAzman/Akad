from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from akad.contract_errors import describe_value, find_unknown_keys, format_validation_error
from akad.errors import ContractLoadError
from akad.models.contract import (
    UNKNOWN_KEYS_CONTEXT,
    DataContract,
    UnknownContractKeyWarning,
    external_stacklevel,
)

# The contract model for each apiVersion Akad reads. A future format version
# adds its entry here, with whatever step upgrades it to the current model.
API_VERSIONS: dict[str, type[DataContract]] = {
    "datacontract/v1": DataContract,
}
SUPPORTED_API_VERSIONS: tuple[str, ...] = tuple(API_VERSIONS)

_REQUIRED = "apiVersion, kind, metadata and dataset"
_TOP_LEVEL_KINDS = {list: "a list", str: "a string", int: "a number", float: "a number", bool: "a boolean"}
_STRICT_HINT = (
    "Unknown keys are errors since Akad 3.3.0. Fix or remove them, or pass strict=False "
    "to load_contract() or DataContractValidator() (--no-strict in the CLI) to only warn about them."
)


def load_contract(path: str | Path, *, strict: bool = True) -> DataContract:
    """Load and validate a contract YAML file.

    Raises :class:`akad.ContractLoadError` (a ``ValueError``) when the file is
    missing or unreadable, is not valid YAML (the message gives the line and
    column), is empty or not a mapping, has an ``apiVersion`` Akad does not
    support, or does not validate. The message has one line per problem,
    ``<contract path>: <key path>: <what is wrong>``; the original exception
    (``FileNotFoundError``, ``yaml.YAMLError``, ``pydantic.ValidationError``)
    is its ``__cause__``.

    Unknown keys (usually typos, such as ``freshnes:``) are errors. With
    ``strict=False`` they are ignored with an :class:`UnknownContractKeyWarning`
    instead, one per key, naming the contract path and the key path.
    """
    where = str(path)
    raw = _read_yaml(path, where)
    model = _model_for(raw, where)
    unknown = find_unknown_keys(model, raw)
    try:
        contract = model.model_validate(raw, context={UNKNOWN_KEYS_CONTEXT: "ignore"})
    except ValidationError as exc:
        # A typo is often why a required key is missing: show unknown keys too.
        lines = [u.error_line() for u in unknown] + format_validation_error(exc)
        raise ContractLoadError(_message(where, lines, hint=strict and bool(unknown)), where) from exc
    if unknown and strict:
        raise ContractLoadError(_message(where, [u.error_line() for u in unknown], hint=True), where)
    for u in unknown:
        warnings.warn(f"{where}: {u.warning_line()}", UnknownContractKeyWarning, stacklevel=external_stacklevel())
    return contract


def _message(where: str, lines: list[str], *, hint: bool = False) -> str:
    text = "\n".join(f"{where}: {line}" for line in lines)
    return f"{text}\n{_STRICT_HINT}" if hint else text


def _read_yaml(path: str | Path, where: str) -> Any:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ContractLoadError(f"Contract file not found: {where}", where) from exc
    except UnicodeDecodeError as exc:
        raise ContractLoadError(
            f"{where}: not a UTF-8 text file (byte {exc.start}: {exc.reason})", where,
        ) from exc
    except OSError as exc:
        raise ContractLoadError(f"Cannot read contract {where}: {exc}", where) from exc
    try:
        return yaml.safe_load(text)
    except yaml.MarkedYAMLError as exc:
        raise ContractLoadError(f"{where}: {_yaml_problem(exc)}", where) from exc
    except yaml.YAMLError as exc:
        raise ContractLoadError(f"{where}: not valid YAML: {exc}", where) from exc


def _yaml_problem(exc: yaml.MarkedYAMLError) -> str:
    mark = exc.problem_mark or exc.context_mark
    where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark else ""
    problem = exc.problem or exc.context or "syntax error"
    text = f"{where}not valid YAML: {problem}"
    if exc.context and exc.problem:
        context = exc.context
        if exc.context_mark and exc.context_mark is not mark:
            context += f" at line {exc.context_mark.line + 1}, column {exc.context_mark.column + 1}"
        text += f" ({context})"
    return text


def _model_for(raw: Any, where: str) -> type[DataContract]:
    """The contract model for *raw*'s apiVersion, after checking that *raw*
    is a mapping. A missing apiVersion is left to validation, which reports
    it with the other problems."""
    if raw is None:
        raise ContractLoadError(
            f"{where}: the file is empty; a contract is a YAML mapping with at least {_REQUIRED}", where,
        )
    if not isinstance(raw, dict):
        raise ContractLoadError(
            f"{where}: the top level is {_TOP_LEVEL_KINDS.get(type(raw), 'a single value')}; "
            f"a contract must be a YAML mapping "
            f"(key: value lines) with at least {_REQUIRED}",
            where,
        )
    if "apiVersion" not in raw:
        return DataContract
    api_version = raw["apiVersion"]
    if not isinstance(api_version, str) or api_version not in API_VERSIONS:
        raise ContractLoadError(
            f"{where}: apiVersion: {describe_value(api_version)} is not supported by this version "
            f"of Akad; supported: {', '.join(SUPPORTED_API_VERSIONS)}",
            where,
        )
    return API_VERSIONS[api_version]
