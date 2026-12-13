"""Fuzz contract loading: whatever a contract file holds, load_contract()
returns a DataContract or raises ContractLoadError (an AkadError, see #52).

Three sources of input:

- arbitrary YAML documents (nested mappings, lists and scalars);
- the example contracts with one random mutation (a value replaced by a
  random one or by a value taken from elsewhere in the contract, a key
  removed or added, a list item duplicated), which reaches the validators
  deep inside the model instead of failing at the top level;
- arbitrary text and bytes, which are mostly not YAML at all.
"""
from __future__ import annotations

import copy
import warnings
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from akad.contract_loader import load_contract
from akad.errors import AkadError, ContractLoadError
from akad.models.contract import DataContract

EXAMPLES = sorted((Path(__file__).resolve().parents[2] / "contracts").glob("*.yaml"))
EXAMPLE_DOCS = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in EXAMPLES]

scalars = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(), st.text(max_size=20),
    st.sampled_from(["", "parquet", "sql", "iceberg", "datacontract/v1", "DataContract", "x > 1", "1.0.0",
                     "warn", "fail", "month", "2024-06", "a@example.com", "${HOME}", "../../etc/passwd"]),
)
yaml_values = st.recursive(
    scalars,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.one_of(st.text(max_size=12), st.sampled_from(["name", "type", "columns"])),
                        children, max_size=4),
    ),
    max_leaves=25,
)


@pytest.fixture(scope="module")
def contract_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("fuzz") / "contract.yaml"


def _load(path: Path, strict: bool) -> DataContract | None:
    """Load *path*; a ContractLoadError is the expected failure, anything
    else propagates and fails the test."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return load_contract(path, strict=strict)
        except ContractLoadError as exc:
            assert isinstance(exc, AkadError)
            assert exc.path == str(path)
            assert str(path) in str(exc)
            return None


def _write(path: Path, document: Any) -> None:
    path.write_text(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8")


# ─── arbitrary documents ─────────────────────────────────────────────────────

@given(document=yaml_values, strict=st.booleans())
def test_any_yaml_document_loads_or_raises_contract_load_error(contract_file, document, strict) -> None:
    _write(contract_file, document)
    _load(contract_file, strict)


@given(
    sections=st.dictionaries(
        st.sampled_from(sorted(DataContract.model_fields)), yaml_values, min_size=1, max_size=6,
    ),
    strict=st.booleans(),
)
def test_random_sections_load_or_raise_contract_load_error(contract_file, sections, strict) -> None:
    document = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
        **sections,
    }
    _write(contract_file, document)
    _load(contract_file, strict)


# ─── mutated example contracts ───────────────────────────────────────────────

def _paths(node: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Every path to a value inside *node* (dict keys and list indexes)."""
    found = [prefix]
    if isinstance(node, dict):
        for key, value in node.items():
            found += _paths(value, (*prefix, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _paths(value, (*prefix, index))
    return found


def _get(node: Any, path: tuple[Any, ...]) -> Any:
    for step in path:
        node = node[step]
    return node


@st.composite
def mutated_examples(draw: st.DrawFn) -> Any:
    document = copy.deepcopy(draw(st.sampled_from(EXAMPLE_DOCS)))
    paths = _paths(document)
    path = draw(st.sampled_from(paths[1:]))
    parent, last = _get(document, path[:-1]), path[-1]
    action = draw(st.sampled_from(["replace", "borrow", "delete", "add_key", "duplicate"]))
    if action == "replace":
        parent[last] = draw(yaml_values)
    elif action == "borrow":
        # a value of the right shape for another key: type confusion
        parent[last] = copy.deepcopy(_get(document, draw(st.sampled_from(paths))))
    elif action == "delete":
        del parent[last]
    elif action == "add_key":
        target = _get(document, path)
        if isinstance(target, dict):
            target[draw(st.text(max_size=12))] = draw(yaml_values)
        else:
            parent[last] = {draw(st.text(max_size=12)): target}
    elif isinstance(parent, list):
        parent.insert(last, copy.deepcopy(parent[last]))
    else:
        parent[last] = [copy.deepcopy(parent[last])] * 2
    return document


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_contracts_load(path: Path) -> None:
    assert isinstance(load_contract(path), DataContract)


@given(document=mutated_examples(), strict=st.booleans())
def test_mutated_example_contracts_load_or_raise_contract_load_error(contract_file, document, strict) -> None:
    _write(contract_file, document)
    _load(contract_file, strict)


# ─── text and bytes that are mostly not YAML ─────────────────────────────────

yaml_fragments = st.lists(
    st.one_of(
        st.text(max_size=10),
        st.sampled_from(["\n", ": ", "- ", "  ", "{", "}", "[", "]", "&a ", "*a", "!!str ", "!!binary ", "? ",
                         "---", "...", "#", "'", '"', "|", ">", "%YAML 1.1", "!!python/object:os.system ",
                         "<<: *a", "\t", "\ufeff", "\x00", "\x85", "\u2028"]),
    ),
    max_size=30,
).map("".join)


@given(text=yaml_fragments, strict=st.booleans())
def test_any_text_loads_or_raises_contract_load_error(contract_file, text, strict) -> None:
    contract_file.write_text(text, encoding="utf-8", errors="surrogatepass")
    _load(contract_file, strict)


@given(data=st.binary(max_size=200))
def test_any_bytes_load_or_raise_contract_load_error(contract_file, data) -> None:
    contract_file.write_bytes(data)
    _load(contract_file, strict=False)


@pytest.mark.xfail(
    strict=True, raises=RecursionError,
    reason="#92: PyYAML's RecursionError escapes load_contract; remove this mark when it is fixed",
)
@pytest.mark.parametrize("text", [
    "[" * 5000 + "]" * 5000,
    "{a: " * 3000 + "1" + "}" * 3000,
    "".join("  " * i + "a:\n" for i in range(2000)),
], ids=["sequence", "flow-mapping", "block-mapping"])
def test_deeply_nested_yaml_raises_contract_load_error(contract_file, text) -> None:
    contract_file.write_text(text, encoding="utf-8")
    with pytest.raises(ContractLoadError):
        load_contract(contract_file)
