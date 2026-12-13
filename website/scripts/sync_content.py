"""Generate the docs pages that must match the code: the API reference (from
docstrings) and the changelog (from CHANGELOG.md).

Run from the repo root before `next build` / `next dev`:

    uv run python website/scripts/sync_content.py

The generated files are git-ignored, so they can never be stale in Git.
"""
from __future__ import annotations

import dataclasses
import enum
import importlib
import inspect
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mdx_text import escape_markdown, frontmatter

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "website" / "content" / "docs"

API = [
    ("Validating", ["akad.sdk.DataContractValidator", "akad.engine.validate", "akad.engine.validate_dataframe"]),
    ("Results", ["akad.models.result.ValidationResult", "akad.models.result.ClauseResult",
                 "akad.models.result.json_safe", "akad.result_schema.load_result_schema"]),
    ("Reports", ["akad.report.to_html", "akad.report.to_markdown", "akad.report.to_junit_xml",
                 "akad.report.write_report", "akad.report.write_results_dir", "akad.report.format_for_path"]),
    ("Failed rows", ["akad.failed_rows.FailedRowsOutput", "akad.failed_rows.FailedRowsError",
                     "akad.failed_rows.write_failed_rows", "akad.failed_rows.split_frame"]),
    ("Exceptions", ["akad.errors.AkadError", "akad.errors.ContractLoadError", "akad.sdk.DataContractError",
                    "akad.sdk.DataContractBreachError", "akad.sdk.DataContractEvaluationError"]),
    ("Contracts", ["akad.contract_loader.load_contract", "akad.models.contract.UnknownContractKeyWarning",
                   "akad.schema.contract_json_schema", "akad.schema.load_contract_schema",
                   "akad.differ.diff_contracts", "akad.differ.DiffEntry", "akad.differ.DiffSeverity"]),
    ("Profiling", ["akad.profiler.profile_dataframe", "akad.profiler.generate_contract",
                   "akad.profiler.contract_to_yaml_dict"]),
    ("Readers and redaction", ["akad.readers.registry.register_reader", "akad.secrets.redact_result"]),
    ("Custom checks", ["akad.checks.CustomCheck", "akad.checks.CheckParams", "akad.checks.CheckData",
                       "akad.checks.register_check", "akad.checks.registered_checks",
                       "akad.checks.unregister_check"]),
    # Airflow and Dagster adapters are left out: their modules need those libraries to import.
    ("Testing and integrations", ["akad.testing.assert_contract", "akad.testing.failure_message",
                                  "akad.integrations.openlineage.to_openlineage_facet",
                                  "akad.integrations.openlineage.to_openlineage_facet_object",
                                  "akad.integrations.otel.traced_validate", "akad.integrations.otel.record_result"]),
    ("Security policy", ["akad.policy.SecurityPolicy", "akad.policy.SecurityPolicyError",
                         "akad.policy.current_policy", "akad.policy.use_policy", "akad.secrets.resolve_env_vars"]),
]

_ROLE = re.compile(r":(?:class|meth|func|exc|attr|mod|data|obj):`~?([^`]+)`")


def _resolve(path: str):
    module, _, name = path.rpartition(".")
    return getattr(importlib.import_module(module), name)


_LITERAL_BLOCK = re.compile(r"::\n\n((?:(?:    .*)?\n?)+)")


def _literal_block(m: re.Match) -> str:
    code = "\n".join(line[4:] for line in m.group(1).rstrip("\n").split("\n"))
    return f":\n\n```python\n{code}\n```\n"


def _doc(obj) -> str:
    text = inspect.getdoc(obj) or ""
    text = _LITERAL_BLOCK.sub(_literal_block, text)  # RST "::" blocks become code
    text = _ROLE.sub(r"`\1`", text)
    text = re.sub(r"(?<!`)``([^`\n]+)``(?!`)", r"`\1`", text)  # RST ``code`` (not fences)
    return escape_markdown(text)


def _signature(name: str, obj, drop_self: bool = False) -> str:
    try:
        try:
            sig = inspect.signature(obj, eval_str=True)
        except Exception:
            sig = inspect.signature(obj)
    except (TypeError, ValueError):
        return f"{name}(...)"
    params = [p for p in sig.parameters.values() if not (drop_self and p.name == "self")]
    sig = sig.replace(parameters=params)
    text = f"{name}{sig}"
    if len(text) <= 88:
        return text
    # One parameter per line, like black, keeping the * and / markers.
    rendered, seen_kw = [], False
    for p in params:
        if p.kind is p.KEYWORD_ONLY and not seen_kw:
            rendered.append("*")
            seen_kw = True
        if p.kind is p.VAR_POSITIONAL:
            seen_kw = True
        rendered.append(str(p))
    ret = "" if sig.return_annotation is inspect.Signature.empty else f" -> {inspect.formatannotation(sig.return_annotation)}"
    return f"{name}(\n" + "".join(f"    {r},\n" for r in rendered) + f"){ret}"


_QUALIFIED = re.compile(r"\b(?:[a-z_][a-z0-9_]*\.)+([A-Z]\w*)")


def _code(text: str) -> str:
    # akad.models.result.ValidationResult -> ValidationResult, pathlib.Path -> Path
    short = _QUALIFIED.sub(lambda m: m.group(1), text)
    return f"```python\n{short}\n```\n"


def _render(path: str) -> str:
    obj = _resolve(path)
    name = path.rsplit(".", 1)[1]
    out = [f"### `{name}`\n", f"<small>`{path}`</small>\n"]
    if inspect.isclass(obj) and issubclass(obj, enum.Enum):
        out.append(_code(f"class {name}({', '.join(b.__name__ for b in obj.__bases__)})"))
        out.append(_doc(obj) + "\n")
        out.append("| Member | Value |\n|---|---|\n" + "".join(f"| `{m.name}` | `{m.value}` |\n" for m in obj))
    elif inspect.isclass(obj) and dataclasses.is_dataclass(obj):
        out.append(_code(_signature(name, obj)))
        out.append(_doc(obj) + "\n")
    elif inspect.isclass(obj):
        init = obj.__init__ if "__init__" in obj.__dict__ else None
        bases = ", ".join(b.__name__ for b in obj.__bases__ if b is not object)
        header = f"class {name}({bases})" if bases else f"class {name}"
        out.append(_code(_signature(name, init, drop_self=True) if init else header))
        out.append(_doc(obj) + "\n")
        for attr, member in obj.__dict__.items():
            if attr.startswith("_") or not inspect.isfunction(member):
                continue
            out.append(f"#### `{name}.{attr}`\n")
            out.append(_code(_signature(attr, member, drop_self=True)))
            out.append(_doc(member) + "\n")
    else:
        out.append(_code(_signature(name, obj)))
        out.append(_doc(obj) + "\n")
    return "\n".join(out)


def api_reference() -> str:
    import akad

    parts = [frontmatter("API Reference", f"The public Python API of akad-framework {akad.__version__}, from its docstrings.")]
    parts.append(
        "This page is generated from the docstrings of the installed package at build time, so it always "
        f"matches release **{akad.__version__}**. For a guided tour, start with the [SDK Reference](./sdk-reference.mdx).\n"
    )
    for section, paths in API:
        parts.append(f"## {section}\n")
        parts.extend(_render(p) for p in paths)
    return "\n".join(parts)


def changelog() -> str:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    text = re.sub(r"\A# .*\n+", "", text)
    return frontmatter("Changelog", "Every release of akad-framework, newest first.") + escape_markdown(text).strip() + "\n"


def main() -> None:
    DOCS.mkdir(parents=True, exist_ok=True)
    for name, content in (("api-reference.mdx", api_reference()), ("changelog.mdx", changelog())):
        (DOCS / name).write_text(content, encoding="utf-8", newline="\n")
        print(f"wrote website/content/docs/{name}")


if __name__ == "__main__":
    main()
