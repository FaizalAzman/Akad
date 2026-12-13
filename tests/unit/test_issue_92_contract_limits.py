"""Issue #92: deeply nested YAML, YAML alias bombs and huge files are refused
with a ContractLoadError instead of a RecursionError, MemoryError or a hang."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml

import akad.contract_loader as loader
from akad import AkadError, ContractLoadError, load_contract

HEAD = """\
apiVersion: datacontract/v1
kind: DataContract
metadata: {name: c, version: "1.0.0", owner: {team: t, email: e}}
"""

# _catalog(): a valid contract; `dataset.catalog_properties` takes any value, so nested
# test values go there. A list under `bomb` is at nesting level 4 (after the top-level
# mapping, `dataset` and `catalog_properties`).
def _catalog(value: str) -> str:
    return HEAD + f"dataset:\n  format: parquet\n  location: x.parquet\n  catalog_properties:\n    bomb: {value}\n"


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "c.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _error(path: Path, **kwargs) -> ContractLoadError:
    with pytest.raises(ContractLoadError) as info:
        load_contract(path, **kwargs)
    return info.value


def _nested_list(levels: int) -> str:
    return "[" * levels + "]" * levels


def _alias_bomb(levels: int, width: int = 10) -> str:
    """A "billion laughs" document: width ** levels values from a few hundred bytes."""
    lines = ["lol:", f"  a0: &a0 [{', '.join(['x'] * width)}]"]
    lines += [f"  a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * width)}]" for i in range(1, levels)]
    return "\n".join(lines) + "\n"


# --- Depth ------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "[" * 5000 + "]" * 5000,
    "{a: " * 3000 + "1" + "}" * 3000,
    "".join("  " * i + "a:\n" for i in range(2000)),
    _catalog(_nested_list(900)),
], ids=["sequence", "flow-mapping", "block-mapping", "valid-contract-with-deep-value"])
def test_deep_yaml_raises_contract_load_error(tmp_path, text):
    path = _write(tmp_path, text)
    err = _error(path)
    assert isinstance(err, AkadError)
    assert str(err).startswith(f"{path}: line ")
    assert "the contract is nested too deeply (more than 100 levels of mappings and lists" in str(err)
    assert "MAX_NESTING_DEPTH" in str(err)
    assert isinstance(err.__cause__, yaml.YAMLError)
    assert err.path == str(path)


def test_depth_limit_is_exact(tmp_path):
    # Lists nested to level 100 load, to level 101 do not.
    ok = _write(tmp_path, _catalog(_nested_list(loader.MAX_NESTING_DEPTH - 3)))
    assert load_contract(ok).dataset.catalog_properties is not None
    too_deep = _write(tmp_path, _catalog(_nested_list(loader.MAX_NESTING_DEPTH - 2)))
    assert "nested too deeply" in str(_error(too_deep))


def test_depth_limit_can_be_changed(tmp_path, monkeypatch):
    path = _write(tmp_path, _catalog(_nested_list(3)))
    load_contract(path)
    monkeypatch.setattr(loader, "MAX_NESTING_DEPTH", 5)
    assert "more than 5 levels" in str(_error(path))


def test_depth_reached_through_aliases_is_refused(tmp_path):
    # Each list is 60 deep, under the limit; the alias puts one inside the other.
    text = _catalog("[&a " + _nested_list(60) + ", " + "[" * 60 + "*a" + "]" * 60 + "]")
    err = str(_error(_write(tmp_path, text)))
    assert "nested too deeply" in err
    assert "counting the values YAML aliases repeat" in err


# --- Aliases ----------------------------------------------------------------

def test_alias_bomb_is_refused_quickly(tmp_path):
    path = _write(tmp_path, _alias_bomb(9))      # 10**9 values from ~500 bytes
    start = time.perf_counter()
    err = str(_error(path))
    assert time.perf_counter() - start < 5
    assert f"{path}: line " in err
    assert "YAML aliases (*name) expand the contract to more than 1,000,000 values" in err
    assert "MAX_YAML_VALUES" in err


def test_alias_bomb_inside_a_valid_contract_is_refused(tmp_path):
    # catalog_properties accepts any value: without the check this loads and
    # anything that walks the contract (model_dump, diff) expands 10**9 values.
    bomb = "[" + ", ".join(["&b0 [x, x, x, x, x, x, x, x, x, x]"] + [
        f"&b{i} [" + ", ".join([f"*b{i - 1}"] * 10) + "]" for i in range(1, 9)
    ]) + "]"
    assert "expand the contract to more than" in str(_error(_write(tmp_path, _catalog(bomb))))


def test_merge_key_bomb_is_refused(tmp_path):
    # `<<: [*m, *m]` doubles the merged keys at each level.
    lines = ["m0: &m0 {k0: 1}"] + [f"m{i}: &m{i} {{<<: [*m{i - 1}, *m{i - 1}], k{i}: 1}}" for i in range(1, 30)]
    err = str(_error(_write(tmp_path, "\n".join(lines) + "\n")))
    assert "expand the contract to more than" in err


def test_value_limit_can_be_changed(tmp_path, monkeypatch):
    path = _write(tmp_path, _alias_bomb(4))      # over 1,000 values
    assert "unknown key" in str(_error(path))    # within the limit: loads, then fails validation
    monkeypatch.setattr(loader, "MAX_YAML_VALUES", 1000)
    assert "more than 1,000 values" in str(_error(path))


def test_value_limit_without_aliases_does_not_blame_aliases(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "MAX_YAML_VALUES", 20)
    err = str(_error(_write(tmp_path, _catalog("[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]"))))
    assert "the contract has more than 20 values" in err
    assert "YAML aliases" not in err


@pytest.mark.parametrize("text", ["a: &a [1, *a]\n", "a: &a {b: *a}\n", "a: &a [[[{b: *a}]]]\n"],
                         ids=["list", "mapping", "nested"])
def test_recursive_alias_is_refused(tmp_path, text):
    err = _error(_write(tmp_path, text))
    assert "the YAML alias *a is inside the value &a it refers to; a contract cannot contain itself" in str(err)
    assert ": line 1, column " in str(err)


def test_ordinary_aliases_and_merge_keys_still_load(tmp_path):
    text = HEAD.replace("owner: {team: t, email: e}", "owner: &owner {team: t, email: e}") + (
        "dataset: &ds {format: parquet, location: x.parquet}\n"
        "datasets:\n"
        "  gl: {<<: *ds, location: gl.parquet}\n"
        "consumers: [*owner, *owner]\n"
    )
    contract = load_contract(_write(tmp_path, text))
    assert [c.team for c in contract.consumers] == ["t", "t"]
    assert contract.datasets["gl"].location == "gl.parquet"
    assert contract.datasets["gl"].format == "parquet"


# --- File size --------------------------------------------------------------

def test_file_over_the_size_limit_is_refused_without_parsing(tmp_path):
    path = _write(tmp_path, HEAD + "#" * loader.MAX_CONTRACT_BYTES)
    err = _error(path)
    assert str(err) == (
        f"{path}: the file is larger than 5 MiB, the limit for a contract; check that the path names a "
        f"contract file, not a data file (the limit is akad.contract_loader.MAX_CONTRACT_BYTES)"
    )


def test_file_at_the_size_limit_is_read(tmp_path, monkeypatch):
    data = (HEAD + "dataset: {format: parquet, location: x.parquet}\n").encode()
    path = tmp_path / "c.yaml"
    path.write_bytes(data)
    monkeypatch.setattr(loader, "MAX_CONTRACT_BYTES", len(data))
    load_contract(path)
    monkeypatch.setattr(loader, "MAX_CONTRACT_BYTES", len(data) - 1)
    assert "the file is larger than" in str(_error(path))


def test_non_utf8_file_still_reports_the_byte(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_bytes(b"apiVersion: \xff\n")
    assert str(_error(path)) == f"{path}: not a UTF-8 text file (byte 12: invalid start byte)"


# --- RecursionError / MemoryError never escape -------------------------------

def _raise(exc: BaseException):
    def fail(*_args, **_kwargs):
        raise exc
    return fail


VALID = HEAD + "dataset: {format: parquet, location: x.parquet}\n"
INVALID = VALID + "on_breach: maybe\n"


@pytest.mark.parametrize(("target", "text"), [
    ("yaml.load", VALID),                         # YAML parsing
    ("find_unknown_keys", VALID),                 # the unknown-key walk
    ("format_validation_error", INVALID),         # the error formatter
], ids=["parse", "unknown-keys", "formatter"])
def test_recursion_error_becomes_contract_load_error(tmp_path, monkeypatch, target, text):
    obj, _, name = target.rpartition(".")
    monkeypatch.setattr(getattr(loader, obj) if obj else loader, name, _raise(RecursionError("deep")))
    path = _write(tmp_path, text)
    err = _error(path)
    assert str(err) == f"{path}: the contract is nested too deeply to load (Python's recursion limit was reached)"
    assert isinstance(err.__cause__, RecursionError)


def test_recursion_error_in_model_validation_becomes_contract_load_error(tmp_path, monkeypatch):
    monkeypatch.setattr(loader.DataContract, "model_validate", _raise(RecursionError("deep")))
    err = _error(_write(tmp_path, VALID))
    assert "nested too deeply to load" in str(err)


def test_memory_error_becomes_contract_load_error(tmp_path, monkeypatch):
    monkeypatch.setattr(loader.yaml, "load", _raise(MemoryError()))
    path = _write(tmp_path, VALID)
    err = _error(path)
    assert str(err) == f"{path}: the contract is too large to load (out of memory)"
    assert isinstance(err.__cause__, MemoryError)
