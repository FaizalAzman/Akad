"""The ``akad`` command line.

Every command uses one exit-code table:

- ``0``: success (contract valid, dataset compliant, no breaking change, file written);
- ``1``: the check found a problem (a breach for ``validate``, a breaking change for ``diff``);
- ``2``: invalid input or could not evaluate (missing or invalid contract, unreadable
  dataset, unwritable output file, bad option). Errors go to stderr as ``Error: ...``,
  without a traceback.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import warnings
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import typer

from akad import __version__
from akad.contract_loader import load_contract
from akad.failed_rows import FailedRowsFormat
from akad.models.contract import DataContract, UnknownContractKeyWarning
from akad.models.result import ClauseStatus, OverallStatus, ValidationResult
from akad.report import ReportFormat

if TYPE_CHECKING:
    import pandas as pd

    from akad.secrets import RedactMode

app = typer.Typer(
    name="akad",
    help="Akad: Data Contract Framework CLI. Exit codes: 0 success, 1 breach or breaking change, "
         "2 invalid input or could not evaluate.",
    no_args_is_help=True,
)



class LogLevel(StrEnum):
    debug = "debug"
    info = "info"
    warning = "warning"
    error = "error"
    critical = "critical"


class TextOrJson(StrEnum):
    text = "text"
    json = "json"


class Gate(StrEnum):
    warn = "warn"
    fail = "fail"


class RedactModeOption(StrEnum):
    all = "all"
    classified = "classified"
    none = "none"


class DatasetFormat(StrEnum):
    parquet = "parquet"
    sql = "sql"


class TraceFormat(StrEnum):
    csv = "csv"
    md = "md"

_LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"

_STRICT_HELP = (
    "--strict (the default since 3.3.0): unknown contract keys (usually typos) are an error. "
    "--no-strict: they are a warning"
)


def _use_utf8_output() -> None:
    """Make stdout and stderr UTF-8, so the ✓/✗ icons do not crash on a
    non-UTF-8 console (the cp1252 default on many Windows setups), where
    typer.echo() would raise UnicodeEncodeError instead of printing.

    Called by the CLI callback, not at import: importing ``akad.cli`` leaves
    the streams alone.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


class _SkipReportedRunErrors(logging.Filter):
    """Drop the engine's run-level error record ("Validation error ...") and
    the SDK's record of checks that failed with ``on_fail: warn``.

    The CLI prints both in the result, so at the default log level they would
    appear twice. ``--log-level info`` or ``debug`` keeps them.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "akad.sdk" and hasattr(record, "akad_warned_clauses"):
            return False
        return not (record.name == "akad.engine" and getattr(record, "akad_status", None) == OverallStatus.ERROR.value)


_HANDLER_NAME = "akad-cli"


def _configure_logging(level: str) -> None:
    """Send the ``akad`` loggers' records at *level* and above to stderr,
    one line each. Replaces a handler installed by an earlier call."""
    numeric = getattr(logging, level.upper())
    logger = logging.getLogger("akad")
    for old in [h for h in logger.handlers if h.get_name() == _HANDLER_NAME]:
        logger.removeHandler(old)
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    handler.setLevel(numeric)
    if numeric > logging.INFO:
        handler.addFilter(_SkipReportedRunErrors())
    logger.addHandler(handler)
    logger.setLevel(numeric)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"akad {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(  # noqa: ARG001  (handled by its eager callback)
        False, "--version", callback=_print_version, is_eager=True, help="Print the Akad version and exit",
    ),
    log_level: LogLevel = typer.Option(
        LogLevel.warning, "--log-level", case_sensitive=False,
        help="Log records of this level and above go to stderr. info adds one line per run (run_id, status, duration)",
    ),
) -> None:
    _use_utf8_output()
    _configure_logging(log_level.value)


def _fail(message: object) -> NoReturn:
    """Print ``Error: message`` to stderr and exit 2."""
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=2)


def _strict_kwargs(strict: bool | None) -> dict[str, Any]:
    """``strict=`` for the loader only when the flag was given, so the
    loader's own default applies otherwise."""
    return {} if strict is None else {"strict": strict}


def _load_contract_with_warnings(path: Path, strict: bool | None = None) -> tuple[DataContract, list[str]]:
    """Load a contract, collecting UnknownContractKeyWarnings instead of letting
    Python print them with a pydantic stack location. Exits 2 if the contract
    cannot be loaded."""
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", UnknownContractKeyWarning)
            contract = load_contract(path, **_strict_kwargs(strict))
    except Exception as exc:  # load_contract raises ContractLoadError; nothing prints a traceback
        _fail(exc)
    return contract, [str(w.message) for w in caught if issubclass(w.category, UnknownContractKeyWarning)]


def _echo_unknown_key_warnings(messages: Iterable[str]) -> None:
    for message in messages:
        typer.echo(f"Warning: {message}", err=True)


def _write_output(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        _fail(f"cannot write {path}: {exc}")


def _check_outputs(targets: dict[str, str | None]) -> None:
    """Exit 2 before the run for an output that no filesystem can write."""
    from akad.outputs import check_target

    for option, target in targets.items():
        try:
            if target is not None:
                check_target(target)
        except ValueError as exc:
            _fail(f"{option}: {exc}")


def _report_format(
    report: str | None, report_format: ReportFormat | None, results_dir: str | None,
) -> ReportFormat | None:
    """The format of ``--report``; exits 2 before the run for options that
    cannot work (an unknown extension, ``--report-format`` with nowhere to write)."""
    from akad.report import format_for_path

    if report is None:
        if report_format is not None and results_dir is None:
            _fail("--report-format needs --report PATH or --results-dir DIR")
        return None
    if report_format is not None:
        return report_format
    try:
        return format_for_path(report)
    except ValueError as exc:
        _fail(f"--report: {exc}")


def _redact_mode(redact: bool | None, redact_mode: RedactModeOption | None) -> RedactMode | None:
    """The mode --redact/--no-redact and --redact-mode give, or None if
    neither is given; exits 2 if they disagree."""
    from akad.secrets import parse_redact_mode

    switch = parse_redact_mode(redact)
    chosen = parse_redact_mode(redact_mode.value) if redact_mode is not None else None
    if switch is not None and chosen is not None and switch != chosen:
        flag = "--redact" if redact else "--no-redact"
        _fail(f"{flag} means --redact-mode {switch}, which contradicts --redact-mode {chosen}; give one of them")
    return chosen or switch


def _write_run_files(
    result: ValidationResult,
    contract: DataContract,
    report: str | None,
    report_fmt: ReportFormat | None,
    report_format: ReportFormat | None,
    results_dir: str | None,
) -> list[str | Path]:
    """Write the ``--report`` file and the ``--results-dir`` files; exits 2
    if one cannot be written."""
    from akad.outputs import shown
    from akad.report import write_report, write_results_dir

    written: list[str | Path] = []
    try:
        if report is not None and report_fmt is not None:
            written.append(write_report(result, report, report_fmt, contract))
        if results_dir is not None:
            # --report-format alone puts the report in the results directory.
            in_dir = report_format if report is None else None
            written += write_results_dir(result, results_dir, contract=contract, report_format=in_dir)
    except OSError as exc:
        _fail(f"cannot write {shown(exc.filename or results_dir or report or '')}: {exc.strerror or exc}")
    return written


@app.command()
def validate(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    output:   TextOrJson = typer.Option(TextOrJson.text, "--output", "-o", help="Output format"),
    periods:  str | None = typer.Option(None, "--periods", help="Periods to check, e.g. 2023-12..2024-12 or 2024-06 (contracts with a `periods` section)"),
    max_keys: int  = typer.Option(20, "--max-keys", help="Violating keys reported per rule (0 = all)"),
    redact:   bool | None = typer.Option(
        None, "--redact/--no-redact",
        help="Mask values read from the data in the output (--redact-mode all / none). "
             "Default: AKAD_REDACT_VALUES",
    ),
    redact_mode: RedactModeOption | None = typer.Option(
        None, "--redact-mode",
        help="all: mask every value read from the data. classified: mask values of columns classified "
             "pii or confidential only. none: mask nothing. Default: AKAD_REDACT_VALUES (all, classified, "
             "none, or 1/true/yes for all), else none",
    ),
    on_breach: Gate | None = typer.Option(
        None, "--on-breach",
        help="Override the contract's on_breach. warn: a breach is reported and exits 0. "
             "Default: a breach exits 1, whatever the contract says",
    ),
    on_error: Gate | None = typer.Option(
        None, "--on-error",
        help="Override the contract's on_error. warn: an evaluation error is reported and exits 0. "
             "Default: an evaluation error exits 2, whatever the contract says",
    ),
    strict: bool | None = typer.Option(None, "--strict/--no-strict", help=_STRICT_HELP),
    fail_on_skipped: bool = typer.Option(
        False, "--fail-on-skipped", help="A SKIPPED clause (no rows to check) makes the result a breach",
    ),
    report: str | None = typer.Option(
        None, "--report",
        help="Write an evidence report of the run to this file. Format from the extension "
             "(.html, .htm, .md, .markdown) unless --report-format is given. "
             "A local path or a URI such as s3://bucket/evidence.html",
    ),
    report_format: ReportFormat | None = typer.Option(
        None, "--report-format",
        help="Format of the report: html or md. With --results-dir and no --report, "
             "the report is written there as report.html or report.md",
    ),
    results_dir: str | None = typer.Option(
        None, "--results-dir",
        help="Write <run_id>.json (the result, as -o json) and junit.xml (one test case per clause) "
             "into this directory, creating it. A local path or a URI such as s3://bucket/results",
    ),
    failed_rows: str | None = typer.Option(
        None, "--failed-rows",
        help="Write the rows that failed row-level clauses into DIR/<run_id>/: one file per clause and "
             "manifest.json. With redaction on, only row numbers, clause names and rule ids are written "
             "unless --failed-rows-include-values is given. DIR is a local path or a URI such as s3://bucket/failed",
    ),
    failed_rows_format: FailedRowsFormat | None = typer.Option(
        None, "--failed-rows-format", help="Format of the --failed-rows files: parquet (default) or csv",
    ),
    failed_rows_include_values: bool = typer.Option(
        False, "--failed-rows-include-values",
        help="Write the rows' values into the --failed-rows files even with redaction on",
    ),
) -> None:
    """Validate a dataset against its contract.

    Exit codes: 0 compliant, 1 breach, 2 contract or dataset could not be evaluated,
    or a report or results file could not be written.
    A result with both failed and errored clauses is a breach: exit 1, with the
    errored clauses listed. Checks set to on_fail: warn that fail are listed
    under "Warnings" and do not change the exit code. The contract's on_breach and on_error do not change
    the exit code; --on-breach warn and --on-error warn do (exit 0).
    With redaction on, the report and the results files carry the redacted result,
    and the --failed-rows files hold no values unless --failed-rows-include-values.
    """
    from akad import outputs
    from akad.sdk import DataContractError, DataContractValidator
    from akad.secrets import redact_result, redaction_mode, sensitive_columns

    mode = _redact_mode(redact, redact_mode) or redaction_mode()
    _check_outputs({"--report": report, "--results-dir": results_dir, "--failed-rows": failed_rows})
    report_fmt = _report_format(report, report_format, results_dir)
    _check_failed_rows_options(failed_rows, failed_rows_format, failed_rows_include_values)

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", UnknownContractKeyWarning)
            validator = DataContractValidator(
                contract_path=contract,
                periods=periods,
                max_keys=max_keys,
                redact_values=mode,
                on_breach=on_breach.value if on_breach else None,
                on_error=on_error.value if on_error else None,
                fail_on_skipped=fail_on_skipped,
                failed_rows_dir=failed_rows,
                failed_rows_format=(failed_rows_format or FailedRowsFormat.parquet).value,
                failed_rows_include_values=True if failed_rows_include_values else None,
                **_strict_kwargs(strict),
            )
        _echo_unknown_key_warnings(str(w.message) for w in caught)
        result = validator.validate()
    except DataContractError as exc:
        result = exc.result  # on_breach / on_error: fail — the exit code below still reflects the status
    except Exception as exc:
        _fail(_failed_rows_error(exc, failed_rows) or exc)

    # validate() returns the raw result to its caller; printing it or writing
    # it to a file is sending it out (CI logs, artifacts), so it is redacted
    # first when asked.
    shown = redact_result(result, mode=mode, contract=validator.contract)
    _print_result(shown, output)
    written = _write_run_files(shown, validator.contract, report, report_fmt, report_format, results_dir)
    if output == TextOrJson.text:
        for path in written:
            typer.echo(f"Wrote {outputs.shown(path)}")
        left_out = not failed_rows_include_values and (mode != "classified" or sensitive_columns(validator.contract))
        _echo_failed_rows(failed_rows, result, mode if left_out else None)
    if result.is_breach and on_breach != Gate.warn:
        raise typer.Exit(code=1)
    could_not_evaluate = result.overall_status == OverallStatus.ERROR or bool(result.errored_clauses)
    if could_not_evaluate and on_error != Gate.warn:
        raise typer.Exit(code=2)


def _check_failed_rows_options(
    directory: str | None, fmt: FailedRowsFormat | None, include_values: bool,
) -> None:
    """Exit 2 before the run for a --failed-rows-* option without --failed-rows."""
    if directory is None and fmt is not None:
        _fail("--failed-rows-format needs --failed-rows DIR")
    if directory is None and include_values:
        _fail("--failed-rows-include-values needs --failed-rows DIR")


def _failed_rows_error(exc: Exception, directory: str | None) -> str | None:
    """The message for a --failed-rows directory that cannot be written, or None."""
    if directory is None or not isinstance(exc, OSError):
        return None
    from akad.outputs import shown

    return f"cannot write failed rows to {shown(directory)}: {exc.strerror or exc}"


def _echo_failed_rows(directory: str | None, result: ValidationResult, mode: RedactMode | None) -> None:
    """Name the --failed-rows manifest, if the run wrote one (not when the
    dataset could not be read), and what redaction (*mode*, None with
    --failed-rows-include-values) left out of the files."""
    from akad.failed_rows import manifest_path
    from akad.outputs import is_uri, shown

    if directory is None:
        return
    path = manifest_path(directory, result.run_id)
    # A URI is not looked up: the credentials may allow writing only.
    if result.error_message is None if is_uri(path) else Path(path).is_file():
        note = {
            "all": " (row numbers only: redaction is on; --failed-rows-include-values adds the values)",
            "classified": " (pii and confidential columns left out; --failed-rows-include-values adds them)",
        }.get(mode or "", "")
        typer.echo(f"Wrote {shown(path)}{note}")


@app.command()
def check(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    strict:   bool | None = typer.Option(None, "--strict/--no-strict", help=_STRICT_HELP),
) -> None:
    """Validate contract YAML syntax without accessing data.

    Exit codes: 0 valid (with --no-strict, unknown keys are printed as
    warnings), 2 missing or invalid contract (also unknown keys, unless --no-strict).
    """
    c, unknown_keys = _load_contract_with_warnings(contract, strict)
    _echo_unknown_key_warnings(unknown_keys)
    typer.echo(f"OK  {c.metadata.name} v{c.metadata.version} — contract is valid")


def _parse_classify(items: list[str]) -> dict[str, str]:
    """``--classify email=pii`` options as ``{"email": "pii"}``; exits 2 on a bad one."""
    from typing import get_args

    from akad.models.contract import Classification

    levels = get_args(Classification)
    out: dict[str, str] = {}
    for item in items:
        column, sep, level = item.rpartition("=")
        if not sep or not column or level not in levels:
            _fail(f"--classify {item!r}: write COLUMN=LEVEL with LEVEL one of {', '.join(levels)}")
        if column in out and out[column] != level:
            _fail(f"--classify gives column {column!r} two levels: {out[column]} and {level}")
        out[column] = level
    return out


def _infer_contract(df: pd.DataFrame, **options: Any) -> DataContract:
    """Profile *df* into a starter contract, printing the profiler's warnings
    (columns the contract will not describe correctly) to stderr."""
    from akad.profiler import ProfilerWarning, generate_contract

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ProfilerWarning)
        try:
            contract = generate_contract(df, **options)
        except ValueError as exc:
            _fail(exc)
    for w in caught:
        if issubclass(w.category, ProfilerWarning):
            typer.echo(f"Warning: {w.message}", err=True)
        else:
            warnings.warn_explicit(w.message, w.category, w.filename, w.lineno)
    return contract


@app.command()
def infer(
    name:              str = typer.Option(..., "--name", "-n", help="Contract name"),
    dataset_format:    DatasetFormat = typer.Option(DatasetFormat.parquet, "--format", "-f", help="Dataset format"),
    location:          str | None = typer.Option(None, "--location", help="Parquet path (format=parquet)"),
    connection_string: str | None = typer.Option(None, "--connection-string", help="DB connection string (format=sql); not written to the contract"),
    connection_env_var: str | None = typer.Option(None, "--connection-env-var", help="Environment variable the contract reads the connection string from (format=sql, default DATABASE_URL). Without --connection-string, the DSN is read from it"),
    table_name:        str | None = typer.Option(None, "--table-name", help="Table name (format=sql)"),
    owner_team:        str = typer.Option("TODO", "--owner-team", help="Owner team; fill in before publishing"),
    owner_email:       str = typer.Option("TODO@example.com", "--owner-email", help="Owner email; fill in before publishing"),
    output:            Path | None = typer.Option(None, "--output", "-o", help="Write YAML to this path instead of stdout"),
    classify:          list[str] | None = typer.Option(
        None, "--classify",
        help="COLUMN=LEVEL (pii, confidential or public); repeat for more columns. Written to the column's "
             "classification. A pii or confidential column gets no sample values (allowed_values, min_value, "
             "max_value). Columns are never classified automatically",
    ),
) -> None:
    """Profile a dataset and scaffold a starter contract YAML.

    For SQL, the contract gets a ``${VAR}`` placeholder, never the connection string itself.
    Classification is set by you with --classify; infer does not detect PII.

    Exit codes: 0 contract written, 2 bad options, unreadable dataset or unwritable output file.
    """
    import yaml

    from akad.models.contract import DatasetSpec
    from akad.policy import SecurityPolicy, use_policy
    from akad.profiler import contract_to_yaml_dict
    from akad.readers.parquet_reader import ParquetReader
    from akad.readers.sql_reader import SQLReader

    classification = _parse_classify(classify or [])
    placeholder: str | None = None
    if dataset_format == DatasetFormat.parquet:
        if not location:
            _fail("--location is required for --format parquet")
        spec = DatasetSpec(format="parquet", location=location)
        reader: ParquetReader | SQLReader = ParquetReader()
    else:  # sql
        if not (connection_string or connection_env_var) or not table_name:
            _fail(
                "--connection-string and --table-name are required for --format sql "
                "(or pass --connection-env-var NAME instead of --connection-string)"
            )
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

    # The person running `akad infer` typed the location or connection string,
    # so the contract security policy does not apply to this read.
    try:
        with use_policy(SecurityPolicy.unrestricted()):
            df = reader.read(spec)
    except Exception as exc:
        _fail(exc)

    contract = _infer_contract(
        df,
        name=name,
        dataset_format=dataset_format.value,
        owner_team=owner_team,
        owner_email=owner_email,
        location=location,
        table_name=table_name,
        connection_string=placeholder,
        classification=classification,
    )

    header = (
        f"# Auto-generated by `akad infer` from {len(df)} row(s) — REVIEW BEFORE USE.\n"
        f"# Every rule below reflects only what this sample looked like; tighten\n"
        f"# allowed_values, volume bounds, and on_breach before relying on this.\n"
    )
    body = yaml.dump(contract_to_yaml_dict(contract), sort_keys=False, default_flow_style=False)
    text = header + body

    if output:
        _write_output(output, text)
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
        _fail(f"--connection-env-var {name!r} is not a valid environment variable name")
    return f"${{{name}}}", name


@app.command()
def diff(
    old_contract: Path = typer.Option(..., "--old", help="Old contract YAML path"),
    new_contract: Path = typer.Option(..., "--new", help="New contract YAML path"),
    output:       TextOrJson = typer.Option(TextOrJson.text, "--output", "-o", help="Output format"),
    strict:       bool | None = typer.Option(None, "--strict/--no-strict", help=_STRICT_HELP),
) -> None:
    """Compare two contract YAML files and flag breaking vs non-breaking changes.

    When the old contract sets compatibility (backward, forward or full), schema
    changes that break it are BREAKING too ("violates compatibility: ...").

    Exit codes: 0 no breaking change, 1 at least one breaking change,
    2 a contract is missing or invalid.
    """
    from akad.differ import DiffSeverity, diff_contracts

    old, old_warnings = _load_contract_with_warnings(old_contract, strict)
    new, new_warnings = _load_contract_with_warnings(new_contract, strict)
    _echo_unknown_key_warnings([*old_warnings, *new_warnings])

    entries = diff_contracts(old, new)
    breaking = [e for e in entries if e.severity == DiffSeverity.BREAKING]

    if output == TextOrJson.json:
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
def compat(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    output:   TextOrJson = typer.Option(TextOrJson.text, "--output", "-o", help="Output format"),
    skip_nullability: bool = typer.Option(
        False, "--skip-nullability",
        help="Report the schema.declared_nullable clauses as SKIPPED instead of checking them "
             "(for writers that mark every column nullable, such as pandas)",
    ),
    strict:   bool | None = typer.Option(None, "--strict/--no-strict", help=_STRICT_HELP),
) -> None:
    """Check the contract's schema section against the producer's schema, without reading rows.

    Reads the Parquet footers and partition keys, the Iceberg table schema or
    the SQL table's columns, and checks declared columns, types, timezone_aware,
    nullable: false and enforce_no_extra_columns. The security policy applies
    as for validate. -o json prints the result format of validate.

    Exit codes: 0 compatible, 1 incompatible, 2 missing or invalid contract,
    no schema section, or producer schema could not be read.
    """
    from akad.compat import check_compatibility

    c, unknown_keys = _load_contract_with_warnings(contract, strict)
    _echo_unknown_key_warnings(unknown_keys)
    result = check_compatibility(c, skip_nullability=skip_nullability)

    if output == TextOrJson.json:
        typer.echo(json.dumps(result.to_dict(), indent=2))
    else:
        _print_compat(result)
    if result.overall_status == OverallStatus.ERROR:
        raise typer.Exit(code=2)
    if result.is_breach:
        raise typer.Exit(code=1)


def _print_compat(result: ValidationResult) -> None:
    verdict = {
        OverallStatus.COMPLIANT: "✓ producer schema is compatible",
        OverallStatus.BREACH:    "✗ producer schema is INCOMPATIBLE",
        OverallStatus.ERROR:     "✗ producer schema could not be checked",
    }[result.overall_status]
    typer.echo(f"{verdict}: {result.contract_name} v{result.contract_version} ({result.dataset_location})")
    if result.error_message:
        typer.echo(f"Error: {result.error_message}")
    skipped = [c for c in result.clause_results if c.status == ClauseStatus.SKIPPED]
    for heading, clauses in (("Failed clauses:", result.failed_clauses), ("Skipped clauses:", skipped)):
        if clauses:
            typer.echo(heading)
            for c in clauses:
                target = f" [{c.clause_target}]" if c.clause_target else ""
                typer.echo(f"  - [{c.clause_type}]{target} {c.message}")
    if result.overall_status != OverallStatus.ERROR:
        counts = result.clause_counts
        typer.echo(f"{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIPPED']} skipped.")


@app.command()
def trace(
    contract: Path = typer.Option(..., "--contract", "-c", help="Path to contract YAML"),
    fmt:      TraceFormat = typer.Option(TraceFormat.csv, "--format", "-f", help="Output format"),
    output:   Path | None = typer.Option(None, "--output", "-o", help="Write to this path instead of stdout"),
    strict:   bool | None = typer.Option(None, "--strict/--no-strict", help=_STRICT_HELP),
) -> None:
    """Write the trace matrix of a contract: source clause -> rule -> status.

    In CSV, a cell starting with = + - @, a tab or a carriage return gets a
    leading ' so a spreadsheet does not run it as a formula.

    Exit codes: 0 written, 2 missing or invalid contract or unwritable output file.
    """
    from akad.trace import to_csv, to_markdown, trace_rows

    c, unknown_keys = _load_contract_with_warnings(contract, strict)
    _echo_unknown_key_warnings(unknown_keys)

    rows = trace_rows(c)
    text = to_csv(rows) if fmt == TraceFormat.csv else to_markdown(rows)
    if output:
        _write_output(output, text)
        typer.echo(f"Wrote {len(rows)} trace line(s) to {output}")
    else:
        typer.echo(text, nl=False)


@app.command()
def schema(
    output: Path | None = typer.Option(None, "--output", "-o", help="Write to this path instead of stdout"),
) -> None:
    """Print the JSON Schema of the contract format (apiVersion datacontract/v1).

    Point an editor or a CI schema check at it. It is the same schema as
    schemas/datacontract-v1.json for this version of Akad.

    Exit codes: 0 printed or written, 2 unwritable output file.
    """
    from akad.schema import schema_text

    text = schema_text()
    if output:
        _write_output(output, text)
        typer.echo(f"Wrote the contract JSON Schema to {output}")
    else:
        typer.echo(text, nl=False)


def _print_result(result: ValidationResult, output: TextOrJson) -> None:
    if output == TextOrJson.json:
        # Exactly the library's result format (schemas/result-v1.json).
        typer.echo(json.dumps(result.to_dict(), indent=2))
    else:
        icon = "✓" if result.overall_status.value == "COMPLIANT" else "✗"
        warned = result.warned_clauses
        note = f" ({len(warned)} warning(s))" if warned else ""
        typer.echo(f"{icon} {result.contract_name} v{result.contract_version}: {result.overall_status.value}{note}")
        if result.error_message:
            typer.echo(f"Error: {result.error_message}")
        for heading, clauses in (("Failed clauses:", result.failed_clauses),
                                 ("Errored clauses:", result.errored_clauses),
                                 ("Warnings (not a breach):", warned)):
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
