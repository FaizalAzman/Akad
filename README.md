# Akad

**Akad** (Malay/Arabic: *contract, covenant* — the term for the underlying contract of any Islamic finance product) is a lightweight, zero-infrastructure Python library and CLI for defining and enforcing data quality contracts and regulatory rules on batch datasets. Built for data engineering pipelines — works standalone, in CI, in Airflow, or on AWS Glue.

[![PyPI](https://img.shields.io/pypi/v/akad-framework.svg)](https://pypi.org/project/akad-framework/)
[![Python 3.11 | 3.12 | 3.13 | 3.14](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/downloads/)
[![Docs](https://img.shields.io/badge/docs-faizalazman.github.io%2FAkad-0b8a5f.svg)](https://faizalazman.github.io/Akad/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

```bash
pip install akad-framework
```

---

## What it does

When a producer pipeline changes a dataset (renames a column, drops rows, adds bad values), downstream consumers break silently. Akad gives you:

- A **contract file** (YAML, versioned in Git) that declares what the dataset must look like
- An **enforcement engine** that validates datasets at pipeline runtime (Parquet/S3, SQL, Apache Iceberg, or in-memory pandas/PyArrow/Polars)
- A **regulatory rule compiler** (DuckDB-backed) for cross-row, aggregate, reconciliation, temporal, and state-transition rules with clause traceability
- A **CLI** (`validate`, `compat`, `check`, `diff`, `infer`, `trace`) for CI/CD and local contract workflows

No separate server, database, or dashboard to deploy or maintain.

---

## Features

### Validation Rules

| Feature | What it checks |
|---|---|
| **Schema — column existence & types** | Column presence and strict types (`string`, `integer`, `long`, `float`, `boolean`, `date`, `timestamp` with optional `timezone_aware`, `decimal`, `array`, `struct`) |
| **Schema — nullable & allowed values** | Non-nullable enforcement, typed `allowed_values`, and optional `enforce_no_extra_columns` |
| **Schema drift between files** | The Parquet files of one directory must agree on the columns the contract uses; a file that renamed, dropped or retyped one fails and is named (`dataset.on_schema_drift: fail \| warn \| ignore`) |
| **Freshness** | `max_age_hours` via file/S3 mtime or `max(check_column)` with future-skew protection, source `timezone` localization, mixed text formats, and epoch columns via `unit` |
| **Volume** | `min_rows` / `max_rows` (`scope: full` or `filtered`) plus relative `max_drop_percentage` / `max_spike_percentage` trends against the previous calendar period of the contract's grain |
| **Requested periods** | A period given with `--periods` that has no rows is reported: a breach when none of them has rows, a warning when some have none (`periods.on_missing: fail \| warn \| ignore`) |
| **Distribution** | Bounds on mean, standard deviation, quantiles, distinct count or ratio and sum, and a population stability index (PSI) against reference bins |
| **Quality** | `max_null_percentage`, null-excluding `max_duplicate_percentage` (percentage limits compared exactly, so a value equal to the limit passes), `min_value` / `max_value` bounds, and per-value checks: `pattern` (RE2 regex, full match), `min_length` / `max_length` (in characters), `unique: true` and decimal `precision` / `scale` |
| **Business rules** | Row-level cross-column expressions evaluated on pandas via a safe whitelist AST evaluator (no `eval()` / `df.eval()`), checked when the contract loads; `NULL` reads as in `row_rules` for every dtype (a `NULL` result is a violation); text functions `matches`, `length`, `lower`, `upper`, `trim`, `starts_with`, `ends_with` (also in the SQL rule sections, with the same results); optional `key` lists the violating rows |
| **Producer schema gate** | `akad compat` checks the schema section against the producer's own schema (Parquet footers, Iceberg table schema, SQL catalog) without reading rows; `compatibility: backward \| forward \| full` makes `akad diff` refuse schema changes that break that policy |
| **Multi-table & multi-month rules** | `row_rules`, `aggregate_rules`, `reconciliation_rules`, `temporal_rules`, `transition_rules` compiled to SQL on DuckDB |
| **Custom checks** | `custom_checks: [{type: my_check, ...}]` names a check written in Python and installed as a package (`akad.checks` entry point) or registered with `akad.register_check()`; parameters are validated when the contract loads, and a check that raises or returns a malformed result gives an `ERROR` clause without stopping the run ([Custom checks](https://faizalazman.github.io/Akad/docs/custom-checks/)) |
| **Warnings and violation limits** | `on_fail: warn` on any check or rule reports a failure as `WARN` without making the run a breach; `max_violations` / `max_violation_percentage` let `allowed_values`, `min_value` / `max_value`, the per-value quality checks, business rules and row rules tolerate a few violating rows (compared exactly) |

See [Rules across rows, tables and months](https://faizalazman.github.io/Akad/docs/rule-types/) and the [example contract](contracts/example_financing_book.yaml).

These rules run on an in-memory DuckDB session with no file, network or extension access, in the UTC time zone. Cap it with `AKAD_DUCKDB_MEMORY_LIMIT`, `AKAD_DUCKDB_THREADS` and `AKAD_RULE_TIMEOUT_SECONDS` (see [The DuckDB session](https://faizalazman.github.io/Akad/docs/rule-types/#the-duckdb-session)).

### Dataset Formats & Scale

- **Parquet** (files, directories and hive-partitioned directories, local + S3/remote, via `pyarrow.dataset`). Akad reads only the columns the contract uses (`required_columns`, SQL rules included), only the further `datasets` some rule uses, and with `--periods` only the rows of those periods (the filter is applied while scanning, so other row groups and partitions are skipped). The SQL rules run on DuckDB over the Arrow data, registered from Python without a copy. Integer and boolean columns arrive as nullable pandas dtypes (`Int64`, `boolean`), so a null never turns integers into floats
- **SQL** (any SQLAlchemy database; integer and boolean columns as nullable dtypes too) with `${ENV_VAR}` interpolation in `connection_string` (only variables the operator allows with `AKAD_ALLOWED_ENV_VARS`), `schema.table` support, an optional `where` row filter (written in the rule expression language, sent as a parameterised query), and automatic engine disposal
- **Apache Iceberg** (`pip install "akad-framework[iceberg]"`) with snapshot-timestamp freshness
- **Pluggable readers** via `akad.register_reader(fmt, cls)`
- **In-memory** `DataContractValidator.validate_dataframe()` supporting pandas DataFrames, PyArrow `Table`/`RecordBatch`, and Polars `DataFrame`/`LazyFrame` with the `[polars]` extra (from an Arrow table only the columns of the row-level checks are converted to pandas; the SQL rules read the Arrow data itself; Polars frames are converted to Arrow, and a `LazyFrame` is collected with only the columns and periods the run needs)

### Breach & Error Modes

| Mode | Behaviour |
|---|---|
| `on_breach: warn` | Returns `ValidationResult` with `is_breach=True`, pipeline continues |
| `on_breach: fail` | Raises `DataContractBreachError`, pipeline halts |
| `on_fail: warn` (on one check) | The check's failure is a `WARN` clause: listed and logged, never a breach, never raises |
| `on_error: fail` | Raises `DataContractEvaluationError` on unreadable datasets or errored rules, also when another rule failed (independent of `on_breach`). If `on_breach: fail` and the result is a breach, `DataContractBreachError` is raised instead and names the errored rules too. Unset, `on_error` follows `on_breach` |

Pass `on_breach_callback` to `DataContractValidator` to integrate with your orchestrator's alerting (Airflow callbacks, Slack, PagerDuty, SNS).

### Redaction

Set `AKAD_REDACT_VALUES=1` (or `redact_values=True`, or `akad validate --redact`) to keep values read from the data out of everything that leaves the process: `akad validate` output, Akad's logs, `DataContractError.result` and the result passed to `on_breach_callback`. The result returned by `validate()` stays complete for the caller; pass it through `akad.secrets.redact_result()` before sending it on. With redaction on, a run-level error is logged as Akad's own prefix only (`Failed to read dataset: [REDACTED]`).

To keep values that are not sensitive for diagnosis, classify columns in the contract (`classification: pii`, `confidential` or `public`) and use `AKAD_REDACT_VALUES=classified` (or `redact_values="classified"`, or `--redact-mode classified`): only values of `pii` and `confidential` columns are masked, plus anything Akad cannot tie to a column. `akad infer --classify email=pii` writes no sample values for such columns, and `akad diff` reports a lowered classification as breaking.

### Security

Contracts written by other teams can run on a worker that holds your credentials, so the operator sets a security policy that no contract can change: which `${ENV_VAR}`s a connection string may use (`AKAD_ALLOWED_ENV_VARS`, none by default), which locations it may read (`AKAD_ALLOWED_LOCATIONS`), and whether it may set URI, SQL connection or Iceberg catalog options. Pass `policy=SecurityPolicy(...)` to set it in code. See [Security model](https://faizalazman.github.io/Akad/docs/security/).

---

## Installation

```bash
pip install akad-framework                   # core — Airflow/Glue workers, CI gates
pip install "akad-framework[rules]"          # + DuckDB for multi-row/multi-table/multi-month rules
pip install "akad-framework[iceberg]"        # + Apache Iceberg reader (pyiceberg)
pip install "akad-framework[polars]"         # + Polars DataFrame/LazyFrame input
pip install "akad-framework[all]"            # everything
```

Python 3.11 to 3.14 (tested on Linux and Windows). Minimum dependency versions are listed in the [installation guide](https://faizalazman.github.io/Akad/docs/installation/). pandas 2.2.2 and later work, but pandas 3 is recommended for large datasets: pandas 2 measured 1.7 to 3.2 times slower on the same contracts.

---

## Quick Start

### 1. Write (or infer) a contract

```bash
akad infer --name daily_sales --location /data/sales/daily.parquet --output contracts/sales.yaml
```

```yaml
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: daily_sales
  version: "1.0.0"
  owner:
    team: Data Engineering
    email: data@example.com
dataset:
  format: parquet
  location: /data/sales/daily.parquet
on_breach: fail
on_error: fail
schema:
  columns:
    - name: sale_id
      type: string
      nullable: false
    - name: amount
      type: float
      nullable: false
    - name: currency_code
      type: string
      allowed_values: [MYR, USD, SGD]
volume:
  min_rows: 1000
quality:
  - column: sale_id
    max_null_percentage: 0.0
    max_duplicate_percentage: 0.0
distribution:                 # statistics of a whole column (NULLs ignored)
  - column: amount
    mean: {min: 50, max: 500}
    quantiles: {p95: {max: 5000}}
    psi:                      # population stability index against reference bins
      max_psi: 0.25
      edges: [-.inf, 100, 1000, .inf]
      proportions: [0.3, 0.5, 0.2]
```

Unknown keys (usually typos such as `freshnes:`) are errors: Akad names the file, the key path and the closest valid key. For completion and typo checks in your editor, start the contract with the line below; the schema, [`schemas/datacontract-v1.json`](schemas/datacontract-v1.json), is generated from the contract model.

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/FaizalAzman/Akad/main/schemas/datacontract-v1.json
```

### 2. Validate via CLI or Python SDK

```bash
akad check --contract contracts/sales.yaml --strict
akad diff --old contracts/sales_v1.yaml --new contracts/sales_v2.yaml
akad compat --contract contracts/sales.yaml        # schema only, no rows read
akad validate --contract contracts/sales.yaml --output json
akad validate --contract contracts/sales.yaml --report evidence.html --results-dir results/
akad trace --contract contracts/example_financing_book.yaml --format md
akad schema --output datacontract-v1.json
```

Every command exits `0` on success, `1` on a breach, an incompatible producer schema or a breaking change, and `2` on invalid input or when it could not evaluate (missing or invalid contract, unreadable dataset, bad option). `akad --version` prints the version; `akad validate --on-breach warn` reports a breach without failing the job. See the [CLI reference](https://faizalazman.github.io/Akad/docs/cli-reference/) for every option.

`--output json` prints the versioned result format (`schema_version`, `run_id`, every clause), the same dict as `result.to_dict()`; its JSON Schema is [`schemas/result-v1.json`](schemas/result-v1.json).

`--report evidence.html` (or `.md`) writes a self-contained evidence report of the run: contract metadata, every clause with its expected and observed values, regulatory source and evidence status, and every rule's severity, override column and effective dates. `--results-dir results/` writes `<run_id>.json` and `junit.xml` (one test case per clause) for CI. `--report`, `--results-dir` and `--failed-rows` take a local path or a URI such as `s3://bucket/results`. From Python: `result.to_html(contract)`, `result.to_markdown(contract)`, `result.to_junit_xml()`. With redaction on, the files carry the redacted result. See [Reports](https://faizalazman.github.io/Akad/docs/reports/).

`--failed-rows failed/` writes the rows that broke each row-level check (warnings and rows within a violation limit included) (nullability, allowed values, quality bounds, business rules, row rules, `unique` rules) to one Parquet file per clause (`--failed-rows-format csv` for CSV), plus a `manifest.json`. With redaction on, the files hold only row numbers and clause names unless `--failed-rows-include-values` is given. From Python, `valid, invalid, result = validator.split(df)` splits a frame into the rows to load and the rows to quarantine. See [Failed rows](https://faizalazman.github.io/Akad/docs/failed-rows/).

```python
from akad import DataContractValidator

result = DataContractValidator(
    contract_path="contracts/sales.yaml",
    on_breach="fail",
    on_error="fail",
).validate()
```

---

## Development Setup

```bash
git clone https://github.com/FaizalAzman/Akad.git
cd Akad

pip install uv
uv sync --group lint
uv run pytest
uv run ruff check .
uv run mypy
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow, [SECURITY.md](SECURITY.md) to report a vulnerability, and the [Code of Conduct](CODE_OF_CONDUCT.md).

---

## License

[MIT](LICENSE) © Faizal Azman

*akad-framework v3.4.0*
