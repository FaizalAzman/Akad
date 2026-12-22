"""The hand-written docs must name what the code has: every command, option,
contract key, clause type, environment variable and module. The API reference
and the changelog page are generated, so they are not checked here."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any, get_args

import pytest
import typer.main
from pydantic import BaseModel

import akad
from akad.cli import app
from akad.models.contract import DataContract
from akad.models.result import RESULT_SCHEMA_VERSION
from akad.result_schema import BUILTIN_CLAUSE_TYPES

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "website" / "content" / "docs"
GENERATED = {"api-reference.mdx", "changelog.mdx"}
PAGES = sorted(p for p in DOCS.glob("*.mdx") if p.name not in GENERATED)
CLI = typer.main.get_command(app)
COMMANDS = dict(CLI.commands)   # type: ignore[attr-defined]


def _page(name: str) -> str:
    return (DOCS / name).read_text(encoding="utf-8")


def _names(text: str, word: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text) is not None


def _models(annotation: Any) -> set[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {annotation}
    return {m for arg in get_args(annotation) for m in _models(arg)}


def _contract_keys() -> set[str]:
    keys, seen, todo = set(), set(), [DataContract]
    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, field in model.model_fields.items():
            keys.add(field.alias or name)
            todo += _models(field.annotation)
    return keys


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_every_command_and_option_is_in_the_cli_reference(command):
    text = _page("cli-reference.mdx")
    assert _names(text, f"akad {command}")
    options = [o for p in COMMANDS[command].params for o in (*p.opts, *p.secondary_opts) if o.startswith("--")]
    missing = [o for o in options if o != "--help" and not _names(text, o)]
    assert not missing, f"cli-reference.mdx does not mention {missing} of akad {command}"


@pytest.mark.parametrize("page", ["index.mdx", "README.md"])
def test_every_command_is_in_the_overviews(page):
    text = (ROOT / page if page == "README.md" else DOCS / page).read_text(encoding="utf-8")
    missing = [c for c in COMMANDS if not _names(text, f"akad {c}")]
    assert not missing, f"{page} does not mention the commands {missing}"


def test_every_contract_key_is_documented():
    text = _page("contract-reference.mdx") + _page("rule-types.mdx")
    missing = sorted(k for k in _contract_keys() if not _names(text, k))
    assert not missing, f"no contract page mentions the keys {missing}"


def test_every_clause_type_is_in_the_result_format():
    text = _page("result-format.mdx")
    # The page describes the clause of a validator that raised once, for all of them.
    missing = [c for c in BUILTIN_CLAUSE_TYPES if not c.endswith("Validator") and f"`{c}`" not in text]
    assert not missing, f"result-format.mdx does not list {missing}"
    assert f'"schema_version": "{RESULT_SCHEMA_VERSION}"' in text


def test_every_environment_variable_is_documented():
    code = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "akad").rglob("*.py"))
    text = "\n".join(p.read_text(encoding="utf-8") for p in PAGES)
    missing = sorted(v for v in set(re.findall(r"\bAKAD_[A-Z_]+[A-Z]\b", code)) if not _names(text, v))
    assert not missing, f"no docs page mentions {missing}"


def test_every_module_is_in_the_project_structure():
    text = _page("contributing.mdx")
    package = ROOT / "akad"
    names = [p.name for p in package.glob("*.py") if p.name != "__init__.py"]
    names += [f"{p.name}/" for p in package.iterdir() if p.is_dir() and p.name != "__pycache__"]
    missing = sorted(n for n in names if f"── {n}" not in text)
    assert not missing, f"the project structure in contributing.mdx lacks {missing}"


def test_every_extra_is_in_the_installation_page():
    text = _page("installation.mdx")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    missing = [e for e in project["optional-dependencies"] if f"[{e}]" not in text]
    assert not missing


def test_the_roadmap_was_reviewed_for_this_minor_version():
    minor = ".".join(akad.__version__.split(".")[:2])
    assert f"Baseline: akad-framework v{minor}" in _page("roadmap.mdx"), (
        "review roadmap.mdx for this release, then update its baseline line"
    )
