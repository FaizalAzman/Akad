from __future__ import annotations

import json
import re
import sys
import warnings
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

from akad.contract_loader import load_contract
from akad.models.contract import DataContract, UnknownContractKeyWarning
from akad.models.result import OverallStatus, ValidationResult

if TYPE_CHECKING:
    import pandas as pd

# Force UTF-8 output so the ✓/✗ icons below don't crash on a non-UTF-8
# console (e.g. the cp1252 default on many Windows setups) — without this,
# typer.echo() raises UnicodeEncodeError instead of printing anything.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

app = typer.Typer(name="akad", help="Akad — Data Contract Framework CLI", no_args_is_help=True)


def _load_contract_with_warnings(path: Path) -> tuple[DataContract, list[str]]:
    """Load a contract, collecting UnknownContractKeyWarnings instead of letting
    Python print them with a pydantic stack location."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", UnknownContractKeyWarning)
        contract = load_contract(path)
    return contract, [str(w.message) for w in caught if issubclass(w.category, UnknownContractKeyWarning)]


def _echo_unknown_key_warnings(messages: Iterable[str]) -> None:
    for message in messages:
        typer.echo(f"Warning: {message}", err=True)


@app.command()
def validate(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    output:   str  = typer.Option("text", "--output", "-o", help="Output format: text|json"),
    periods:  str | None = typer.Option(None, "--periods", help="Periods to check, e.g. 2023-12..2024-12 or 2024-06 (contracts with a `periods` section)"),
    max_keys: int  = typer.Option(20, "--max-keys", help="Violating keys reported per rule (0 = all)"),
    redact:   bool | None = typer.Option(
        None, "--redact/--no-redact",
        help="Mask values read from the data in the output. Default: on when AKAD_REDACT_VALUES is 1, true or yes",
    ),
) -> None:
    """Validate a dataset against its contract.

    Exit codes: 0 compliant, 1 breach, 2 contract or dataset could not be evaluated.
    A result with both failed and errored clauses is a breach: exit 1, with the
    errored clauses listed. on_breach and on_error do not change the exit code.
    """
    from akad.sdk import DataContractError, DataContractValidator
    from akad.secrets import redact_result, should_redact

    redacting = redact if redact is not None else should_redact()

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", UnknownContractKeyWarning)
            validator = DataContractValidator(
                contract_path=contract,
                periods=periods,
                max_keys=max_keys,
                redact_values=redacting,
            )
        _echo_unknown_key_warnings(str(w.message) for w in caught)
        result = validator.validate()
    except DataContractError as exc:
        result = exc.result  # on_breach / on_error: fail — the exit code below still reflects the status
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    # validate() returns the raw result to its caller; printing it is sending
    # it out (CI and scheduler logs), so it is redacted first when asked.
    _print_result(redact_result(result) if redacting else result, output)
    if result.is_breach:
        raise typer.Exit(code=1)
    if result.overall_status == OverallStatus.ERROR:
        raise typer.Exit(code=2)


@app.command()
def check(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    strict:   bool = typer.Option(False, "--strict", help="Fail on unknown keys (usually typos) instead of warning"),
) -> None:
    """Validate contract YAML syntax without accessing data."""
    try:
        c, unknown_keys = _load_contract_with_warnings(contract)
    except Exception as exc:
        typer.echo(f"FAIL  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    for message in unknown_keys:
        typer.echo(f"WARN  {message}", err=True)
    if unknown_keys and strict:
        typer.echo("FAIL  unknown keys found (--strict)", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"OK  {c.metadata.name} v{c.metadata.version} — contract is valid")


def _infer_contract(df: pd.DataFrame, **options: Any) -> DataContract:
    """Profile *df* into a starter contract, printing the profiler's warnings
    (columns the contract will not describe correctly) to stderr."""
    from akad.profiler import ProfilerWarning, generate_contract

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ProfilerWarning)
        try:
            contract = generate_contract(df, **options)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
    for w in caught:
        if issubclass(w.category, ProfilerWarning):
            typer.echo(f"Warning: {w.message}", err=True)
        else:
            warnings.warn_explicit(w.message, w.category, w.filename, w.lineno)
    return contract


@app.command()
def infer(
    name:              str = typer.Option(..., "--name", "-n", help="Contract name"),
    dataset_format:    str = typer.Option("parquet", "--format", "-f", help="Dataset format: parquet|sql"),
    location:          str | None = typer.Option(None, "--location", help="Parquet path (format=parquet)"),
    connection_string: str | None = typer.Option(None, "--connection-string", help="DB connection string (format=sql); not written to the contract"),
    connection_env_var: str | None = typer.Option(None, "--connection-env-var", help="Environment variable the contract reads the connection string from (format=sql, default DATABASE_URL). Without --connection-string, the DSN is read from it"),
    table_name:        str | None = typer.Option(None, "--table-name", help="Table name (format=sql)"),
    owner_team:        str = typer.Option("TODO", "--owner-team", help="Owner team — fill in before publishing"),
    owner_email:       str = typer.Option("TODO@example.com", "--owner-email", help="Owner email — fill in before publishing"),
    output:            Path | None = typer.Option(None, "--output", "-o", help="Write YAML to this path instead of stdout"),
) -> None:
    """Profile a dataset and scaffold a starter contract YAML.

    For SQL, the contract gets a ``${VAR}`` placeholder, never the connection string itself.
    """
    import yaml

    from akad.models.contract import DatasetSpec
    from akad.policy import SecurityPolicy, use_policy
    from akad.profiler import contract_to_yaml_dict
    from akad.readers.parquet_reader import ParquetReader
    from akad.readers.sql_reader import SQLReader

    placeholder: str | None = None
    if dataset_format == "parquet":
        if not location:
            typer.echo("Error: --location is required for --format parquet", err=True)
            raise typer.Exit(code=2)
        spec = DatasetSpec(format="parquet", location=location)
        reader: ParquetReader | SQLReader = ParquetReader()
    elif dataset_format == "sql":
        if not (connection_string or connection_env_var) or not table_name:
            typer.echo(
                "Error: --connection-string and --table-name are required for --format sql "
                "(or pass --connection-env-var NAME instead of --connection-string)",
                err=True,
            )
            raise typer.Exit(code=2)
        placeholder, var_name = _connection_placeholder(connection_string, connection_env_var)
        spec = DatasetSpec(format="sql", connection_string=connection_string or placeholder, table_name=table_name)
        reader = SQLReader()
        if connection_string and connection_string != placeholder:
            typer.echo(
                f"Warning: the connection string was not written to the contract; it reads {placeholder} "
                f"instead. Set {var_name} to the connection string where `akad validate` runs "
                f"(--connection-env-var picks another name). A connection string typed on the command "
                f"line can stay in shell history: next time set {var_name} and pass "
                f"--connection-env-var {var_name} alone.",
                err=True,
            )
        typer.echo(
            f"Note: `akad validate` interpolates {placeholder} only if allowed: "
            f"AKAD_ALLOWED_ENV_VARS={var_name}.",
            err=True,
        )
    else:
        typer.echo(f"Error: unsupported format '{dataset_format}' (use parquet or sql)", err=True)
        raise typer.Exit(code=2)

    # The person running `akad infer` typed the location or connection string,
    # so the contract security policy does not apply to this read.
    try:
        with use_policy(SecurityPolicy.unrestricted()):
            df = reader.read(spec)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    contract = _infer_contract(
        df,
        name=name,
        dataset_format=dataset_format,
        owner_team=owner_team,
        owner_email=owner_email,
        location=location,
        table_name=table_name,
        connection_string=placeholder,
    )

    header = (
        f"# Auto-generated by `akad infer` from {len(df)} row(s) — REVIEW BEFORE USE.\n"
        f"# Every rule below reflects only what this sample looked like; tighten\n"
        f"# allowed_values, volume bounds, and on_breach before relying on this.\n"
    )
    body = yaml.dump(contract_to_yaml_dict(contract), sort_keys=False, default_flow_style=False)
    text = header + body

    if output:
        output.write_text(text, encoding="utf-8")
        typer.echo(f"Wrote starter contract to {output}")
    else:
        typer.echo(text)


_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DEFAULT_CONNECTION_ENV_VAR = "DATABASE_URL"


def _connection_placeholder(connection_string: str | None, env_var: str | None) -> tuple[str, str]:
    """The ``${VAR}`` placeholder `akad infer` writes, and the variable name.

    A connection string that is already a single placeholder is kept as is.
    """
    if connection_string and env_var is None and (m := _PLACEHOLDER.fullmatch(connection_string)):
        return connection_string, m.group(1)
    name = env_var or _DEFAULT_CONNECTION_ENV_VAR
    if not _PLACEHOLDER.fullmatch(f"${{{name}}}"):
        typer.echo(f"Error: --connection-env-var {name!r} is not a valid environment variable name", err=True)
        raise typer.Exit(code=2)
    return f"${{{name}}}", name


@app.command()
def diff(
    old_contract: Path = typer.Option(..., "--old", help="Old contract YAML path"),
    new_contract: Path = typer.Option(..., "--new", help="New contract YAML path"),
    output:       str  = typer.Option("text", "--output", "-o", help="Output format: text|json"),
) -> None:
    """Compare two contract YAML files and flag breaking vs non-breaking changes."""
    from akad.differ import DiffSeverity, diff_contracts

    try:
        old, new = load_contract(old_contract), load_contract(new_contract)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    entries = diff_contracts(old, new)
    breaking = [e for e in entries if e.severity == DiffSeverity.BREAKING]

    if output == "json":
        typer.echo(json.dumps([
            {"severity": e.severity.value, "path": e.path, "message": e.message}
            for e in entries
        ], indent=2))
    else:
        if not entries:
            typer.echo("No differences detected.")
        for e in entries:
            icon = "✗" if e.severity == DiffSeverity.BREAKING else "✓"
            typer.echo(f"  {icon} {e.severity.value:12s} {e.path}: {e.message}")
        if entries:
            typer.echo(f"\n{len(breaking)} breaking, {len(entries) - len(breaking)} non-breaking change(s).")

    if breaking:
        raise typer.Exit(code=1)


@app.command()
def trace(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    fmt:      str  = typer.Option("csv", "--format", "-f", help="Output format: csv|md"),
    output:   Path | None = typer.Option(None, "--output", "-o", help="Write to this path instead of stdout"),
) -> None:
    """Write the trace matrix of a contract: source clause -> rule -> status."""
    from akad.trace import to_csv, to_markdown, trace_rows

    if fmt not in ("csv", "md"):
        typer.echo(f"Error: unsupported format '{fmt}' (use csv or md)", err=True)
        raise typer.Exit(code=2)
    try:
        c, unknown_keys = _load_contract_with_warnings(contract)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    _echo_unknown_key_warnings(unknown_keys)

    rows = trace_rows(c)
    text = to_csv(rows) if fmt == "csv" else to_markdown(rows)
    if output:
        output.write_text(text, encoding="utf-8")
        typer.echo(f"Wrote {len(rows)} trace line(s) to {output}")
    else:
        typer.echo(text, nl=False)


def _print_result(result: ValidationResult, output: str) -> None:
    if output == "json":
        typer.echo(json.dumps({
            "status":          result.overall_status.value,
            "row_count":       result.row_count,
            "error_message":   result.error_message,
            "failed_clauses":  [c.to_dict() for c in result.failed_clauses],
            "errored_clauses": [c.to_dict() for c in result.errored_clauses],
        }, indent=2))
    else:
        icon = "✓" if result.overall_status.value == "COMPLIANT" else "✗"
        typer.echo(f"{icon} {result.contract_name} v{result.contract_version}: {result.overall_status.value}")
        if result.error_message:
            typer.echo(f"Error: {result.error_message}")
        for heading, clauses in (("Failed clauses:", result.failed_clauses),
                                 ("Errored clauses:", result.errored_clauses)):
            if clauses:
                typer.echo(heading)
                for c in clauses:
                    target = f" [{c.clause_target}]" if c.clause_target else ""
                    typer.echo(f"  - [{c.clause_type}]{target} {c.message}")
                    if c.violating_keys:
                        shown = ", ".join(
                            "(" + ", ".join(f"{k}={v}" for k, v in key.items()) + ")" for key in c.violating_keys[:5]
                        )
                        more = " ..." if len(c.violating_keys) > 5 else ""
                        typer.echo(f"      keys: {shown}{more}")


if __name__ == "__main__":
    app()
