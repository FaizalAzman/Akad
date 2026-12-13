"""JSON Schema of the contract format (``apiVersion: datacontract/v1``).

:func:`contract_json_schema` builds the schema from :class:`DataContract`;
the committed copies, ``schemas/datacontract-v1.json`` at the repository root
and ``akad/schemas/datacontract-v1.json`` in the package, are written from it::

    uv run python -m akad.schema

A test fails when a committed copy differs from :func:`contract_json_schema`.
Editors that use yaml-language-server (VS Code's YAML extension, JetBrains
IDEs, Neovim) complete and check a contract that starts with::

    # yaml-language-server: $schema=https://raw.githubusercontent.com/FaizalAzman/Akad/main/schemas/datacontract-v1.json

The schema checks structure: keys, types and allowed values. Some checks
need Python and only :func:`akad.load_contract` makes them: rule
expressions, unique rule names, registered dataset formats, custom check
types and their parameters.
"""
from __future__ import annotations

import json
import sys
from importlib import resources
from pathlib import Path
from typing import Any

from akad.models.contract import DataContract

SCHEMA_FILE = "datacontract-v1.json"
SCHEMA_ID = f"https://raw.githubusercontent.com/FaizalAzman/Akad/main/schemas/{SCHEMA_FILE}"


def contract_json_schema() -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) of a ``datacontract/v1`` contract.

    Keys use their YAML spelling (``apiVersion``, ``schema``). Every section
    rejects keys it does not define (``additionalProperties: false``), as
    :func:`akad.load_contract` does, except a ``custom_checks`` item: it
    requires ``type`` and takes any further key, since the parameters are
    defined by the check (``load_contract`` validates them).
    """
    schema = DataContract.model_json_schema(by_alias=True)
    for definition in [schema, *schema.get("$defs", {}).values()]:
        # A custom_checks item is open: its parameters are defined by the
        # check's own Params model, which load_contract applies.
        if definition.get("type") == "object" and "properties" in definition \
                and definition.get("additionalProperties") is not True:
            definition["additionalProperties"] = False
    schema.update({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": "Akad data contract",
        "description": (
            "An Akad data contract, apiVersion datacontract/v1. Generated from "
            "akad.models.contract.DataContract by akad.schema.contract_json_schema()."
        ),
    })
    return schema


def schema_text() -> str:
    """:func:`contract_json_schema` as the committed files hold it: keys
    sorted, two-space indent, a final newline."""
    return json.dumps(contract_json_schema(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def load_contract_schema() -> dict[str, Any]:
    """The packaged ``akad/schemas/datacontract-v1.json``."""
    text = resources.files("akad").joinpath("schemas", SCHEMA_FILE).read_text(encoding="utf-8")
    schema: dict[str, Any] = json.loads(text)
    return schema


def schema_paths(repo_root: Path | None = None) -> list[Path]:
    """Where the schema is committed: the package copy and ``schemas/`` at the repo root."""
    package_dir = Path(__file__).resolve().parent
    root = repo_root or package_dir.parent
    return [package_dir / "schemas" / SCHEMA_FILE, root / "schemas" / SCHEMA_FILE]


def main() -> None:
    """Write the schema files (``python -m akad.schema``)."""
    text = schema_text()
    for path in schema_paths():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        sys.stdout.write(f"wrote {path}\n")


if __name__ == "__main__":
    main()
