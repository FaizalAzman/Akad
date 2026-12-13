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

# Limits on what load_contract reads. Real contracts are a few kilobytes, a
# few levels deep, and repeat little; these bounds are far above that and
# keep a wrong path (a data file), a corrupt file or a hostile one from
# exhausting the Python stack, memory or time. Module attributes, so a
# caller with an unusual contract can raise them.
MAX_CONTRACT_BYTES = 5 * 1024 * 1024
"""Largest contract file load_contract reads, in bytes (5 MiB)."""
MAX_NESTING_DEPTH = 100
"""Most mappings and lists nested inside each other, counting the values YAML aliases repeat."""
MAX_YAML_VALUES = 1_000_000
"""Most YAML values (scalars, mappings, lists) in a contract once YAML aliases are expanded."""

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

    A file larger than :data:`MAX_CONTRACT_BYTES`, nested more than
    :data:`MAX_NESTING_DEPTH` levels, whose YAML aliases expand it past
    :data:`MAX_YAML_VALUES` values, or with a recursive alias is refused with
    a ``ContractLoadError`` before it is validated. A ``RecursionError`` or
    ``MemoryError`` raised while loading also becomes a ``ContractLoadError``.
    """
    where = str(path)
    try:
        return _load(path, where, strict)
    except RecursionError as exc:
        raise ContractLoadError(
            f"{where}: the contract is nested too deeply to load (Python's recursion limit was reached)", where,
        ) from exc
    except MemoryError as exc:
        raise ContractLoadError(f"{where}: the contract is too large to load (out of memory)", where) from exc


def _load(path: str | Path, where: str, strict: bool) -> DataContract:
    raw = _read_yaml(path, where)
    model = _model_for(raw, where)
    unknown = find_unknown_keys(model, raw)
    raw = _resolve_psi_references(raw, Path(path), where)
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


_BIN_KEYS = ("edges", "categories", "proportions")


def _resolve_psi_references(raw: dict[str, Any], contract_path: Path, where: str) -> dict[str, Any]:
    """*raw* with every ``distribution[].psi.reference`` file read into the
    entry's ``edges`` / ``categories`` and ``proportions``, which the model
    then validates. ``reference`` stays, so ``akad diff`` sees a new path.

    The file is a local JSON or YAML mapping of those keys, read with the
    same limits as a contract; a relative path is relative to the contract's
    directory. The operator's security policy (``AKAD_ALLOWED_LOCATIONS``,
    :func:`akad.policy.current_policy`) must allow its location."""
    entries = raw.get("distribution")
    if not isinstance(entries, list):
        return raw
    resolved = []
    for i, entry in enumerate(entries):
        psi = entry.get("psi") if isinstance(entry, dict) else None
        if isinstance(psi, dict) and "reference" in psi:
            entry = {**entry, "psi": _read_reference(psi, contract_path, f"distribution[{i}].psi", where)}
        resolved.append(entry)
    return {**raw, "distribution": resolved}


def _read_reference(psi: dict[str, Any], contract_path: Path, key: str, where: str) -> dict[str, Any]:
    from akad.policy import SecurityPolicyError, current_policy

    def fail(problem: str) -> ContractLoadError:
        return ContractLoadError(f"{where}: {key}.reference: {problem}", where)

    reference = psi["reference"]
    given = [k for k in _BIN_KEYS if k in psi]
    if given:
        raise fail(f"give the bins inline or in a reference file, not both; remove {', '.join(given)} or reference")
    if not isinstance(reference, str) or not reference.strip():
        raise fail(f"expected the path of a JSON or YAML file; got {describe_value(reference)}")
    if "://" in reference:
        raise fail("the reference must be a local file path (relative to the contract), not a URI")
    file = Path(reference)
    if not file.is_absolute():
        file = contract_path.parent / file
    try:
        current_policy().check_location(str(file), field_name=f"{key}.reference")
    except SecurityPolicyError as exc:
        raise ContractLoadError(f"{where}: {exc}", where) from exc
    try:
        data = _read_yaml(file, str(file))
    except ContractLoadError as exc:
        raise fail(f"cannot read the reference file: {exc}") from exc
    if not isinstance(data, dict):
        raise fail(f"{file} must hold a mapping with edges (or categories) and proportions")
    unknown = sorted(str(k) for k in data if k not in _BIN_KEYS)
    if unknown:
        raise fail(f"{file} has unknown key(s) {unknown}; expected edges or categories, and proportions")
    return {**psi, **data}


def _message(where: str, lines: list[str], *, hint: bool = False) -> str:
    text = "\n".join(f"{where}: {line}" for line in lines)
    return f"{text}\n{_STRICT_HINT}" if hint else text


def _read_yaml(path: str | Path, where: str) -> Any:
    limit = MAX_CONTRACT_BYTES
    try:
        with Path(path).open("rb") as f:
            data = f.read(limit + 1)
    except FileNotFoundError as exc:
        raise ContractLoadError(f"Contract file not found: {where}", where) from exc
    except OSError as exc:
        raise ContractLoadError(f"Cannot read contract {where}: {exc}", where) from exc
    if len(data) > limit:
        raise ContractLoadError(
            f"{where}: the file is larger than {_size(limit)}, the limit for a contract; check that the "
            f"path names a contract file, not a data file (the limit is "
            f"akad.contract_loader.MAX_CONTRACT_BYTES)",
            where,
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractLoadError(
            f"{where}: not a UTF-8 text file (byte {exc.start}: {exc.reason})", where,
        ) from exc
    try:
        return yaml.load(text, Loader=_ContractYamlLoader)  # noqa: S506 - a SafeLoader subclass
    except _YamlLimitError as exc:
        mark = f"line {exc.mark.line + 1}, column {exc.mark.column + 1}: " if exc.mark else ""
        raise ContractLoadError(f"{where}: {mark}{exc.message}", where) from exc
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


def _size(n: int) -> str:
    mib = n / (1024 * 1024)
    return f"{mib:g} MiB" if mib >= 1 else f"{n} bytes"


class _YamlLimitError(yaml.YAMLError):
    """A YAML document that is too deep, too big once its aliases are
    expanded, or recursive. *message* is the user-facing text."""

    def __init__(self, message: str, mark: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.mark = mark


class _ContractYamlLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` with limits, checked before anything recurses deeply.

    PyYAML's composer recurses once per nesting level, so a deep document hits
    Python's recursion limit; this loader refuses nesting past
    :data:`MAX_NESTING_DEPTH` while composing. YAML aliases (``*name``) reuse
    the node they refer to, so a short file can describe a huge tree (the
    "billion laughs" pattern); after composing, the tree each alias stands for
    is counted, without expanding it, against :data:`MAX_YAML_VALUES` and
    :data:`MAX_NESTING_DEPTH`. An alias inside the value it refers to would make
    the contract a cycle and is refused too.
    """

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._depth = 0
        self._open_anchors: set[str] = set()
        self._has_aliases = False

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            self._has_aliases = True
            event = self.peek_event()
            if event.anchor in self._open_anchors:
                raise _YamlLimitError(
                    f"the YAML alias *{event.anchor} is inside the value &{event.anchor} it refers to; "
                    f"a contract cannot contain itself",
                    event.start_mark,
                )
        return super().compose_node(parent, index)

    def compose_sequence_node(self, anchor: str | None) -> Any:
        return self._compose_collection(super().compose_sequence_node, anchor)

    def compose_mapping_node(self, anchor: str | None) -> Any:
        return self._compose_collection(super().compose_mapping_node, anchor)

    def _compose_collection(self, compose: Any, anchor: str | None) -> Any:
        if self._depth >= MAX_NESTING_DEPTH:
            raise _YamlLimitError(_too_deep(), self.peek_event().start_mark)
        self._depth += 1
        if anchor is not None:
            self._open_anchors.add(anchor)
        try:
            return compose(anchor)
        finally:
            self._depth -= 1
            if anchor is not None:
                self._open_anchors.discard(anchor)

    def get_single_node(self) -> Any:
        node = super().get_single_node()
        if node is not None:
            _check_expanded_size(node, self._has_aliases)
        return node


def _too_deep(aliases: bool = False) -> str:
    counting = ", counting the values YAML aliases repeat" if aliases else ""
    return (
        f"the contract is nested too deeply (more than {MAX_NESTING_DEPTH} levels of mappings and "
        f"lists{counting}; the limit is akad.contract_loader.MAX_NESTING_DEPTH)"
    )


def _check_expanded_size(root: yaml.Node, has_aliases: bool) -> None:
    """Count the values and nesting depth of *root* with every alias expanded,
    without expanding them: each node is visited once (an alias is the same
    node object as its anchor) and its expanded size and depth are memoised.
    The composer has refused cycles, so the node graph is acyclic."""
    size: dict[int, int] = {}
    depth: dict[int, int] = {}
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, children_done = stack.pop()
        if id(node) in size:
            continue
        children = _children(node)
        if not children_done:
            stack.append((node, True))
            stack.extend((child, False) for child in children if id(child) not in size)
            continue
        size[id(node)] = 1 + sum(size[id(c)] for c in children)
        depth[id(node)] = 1 + max((depth[id(c)] for c in children), default=0) if _is_collection(node) else 0
        if size[id(node)] > MAX_YAML_VALUES:
            grows = "YAML aliases (*name) expand the contract to" if has_aliases else "the contract has"
            raise _YamlLimitError(
                f"{grows} more than {MAX_YAML_VALUES:,} values; a contract that large is not "
                f"supported (the limit is akad.contract_loader.MAX_YAML_VALUES)",
                node.start_mark,
            )
        if depth[id(node)] > MAX_NESTING_DEPTH:
            raise _YamlLimitError(_too_deep(aliases=has_aliases), node.start_mark)


def _is_collection(node: yaml.Node) -> bool:
    return isinstance(node, (yaml.SequenceNode, yaml.MappingNode))


def _children(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.SequenceNode):
        return list(node.value)
    if isinstance(node, yaml.MappingNode):
        return [n for pair in node.value for n in pair]
    return []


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
