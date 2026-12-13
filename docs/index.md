# Akad

**Akad** (Malay/Arabic: *contract, covenant* — the term for the underlying contract of any Islamic finance product) is a lightweight, zero-infrastructure Python library and CLI for defining and enforcing data quality contracts and regulatory rules on batch datasets. Built for data engineering pipelines — works standalone, in CI, in Airflow, or on AWS Glue.

```bash
pip install akad-framework
```

## What it does

When a producer pipeline changes a dataset (renames a column, drops rows, adds bad values), downstream consumers break silently. Akad gives you:

- A **contract file** (YAML, versioned in Git or S3) that declares what the dataset must look like
- An **enforcement engine** that validates the dataset against the contract at pipeline runtime (Parquet/S3, SQL, Iceberg, or in-memory DataFrame / PyArrow Table)
- A **regulatory rule compiler** (DuckDB-backed) for cross-row, aggregate, reconciliation, temporal, and state-transition rules with source traceability
- A **CLI** (`validate`, `check`, `diff`, `infer`, `trace`) for CI/CD and local contract workflows

## Features

### Validation Rules

| Feature | What it checks |
|---|---|
| **Schema — column existence** | Every declared column is present in the dataset |
| **Schema — column types** | Column dtype matches declared type (`string`, `integer`, `long`, `float`, `boolean`, `date`, `timestamp`, `decimal`, `array`, `struct`) |
| **Schema — nullable** | Non-nullable columns have zero null values |
| **Schema — allowed values** | Column contains only the declared set of typed allowed values |
| **Schema — no extra columns** | Dataset has no undeclared columns (optional, off by default) |
| **Freshness** | Dataset was updated within `max_age_hours` (file/S3 mtime or `max(check_column)` with future-skew protection and source timezone support) |
| **Volume** | Row count within `min_rows` / `max_rows` (full or period-filtered scope) plus relative drop/spike trend checks |
| **Quality — null / duplicate / range** | Null rate, null-excluding duplicate rate, and `min_value` / `max_value` bounds |
| **Business rules** | Cross-column/conditional expressions evaluated via a safe whitelist AST evaluator (no `eval()` / `df.eval()`), fail-closed on `NA`; optional `key` lists the violating rows |
| **Multi-table & multi-month rules** | `row_rules`, `aggregate_rules`, `reconciliation_rules`, `temporal_rules`, and `transition_rules` compiled to SQL on in-process DuckDB |

### Dataset Formats & Pluggable Readers

| Format | How |
|---|---|
| **Parquet** | Local path or S3/remote URI via `pyarrow` with automatic column pruning and filter pushdown |
| **SQL** | Any SQLAlchemy-supported database via `table_name` (including `schema.table`) + `connection_string` with `${ENV_VAR}` interpolation |
| **Iceberg** | Apache Iceberg tables via `pyiceberg` (`pip install "akad-framework[iceberg]"`) |
| **Custom** | Register any custom `DataReader` via `akad.register_reader(fmt, cls)` |

### Breach & Error Modes

| Mode | Behaviour |
|---|---|
| `on_breach: warn` | Returns `ValidationResult` with `is_breach=True`, pipeline continues |
| `on_breach: fail` | Raises `DataContractBreachError`, pipeline halts |
| `on_error: fail` | Raises `DataContractEvaluationError` on unreadable datasets or errored rules (independent of `on_breach`) |

Both exceptions subclass `DataContractError` and carry the full result as `.result`. Pass `on_breach_callback` to `DataContractValidator` to plug into your orchestrator's alerting (Slack, PagerDuty, Airflow callbacks, etc.).

### CLI

- `akad infer` — profile an existing dataset and scaffold a starter contract YAML
- `akad diff` — compare two contract YAML files, flag breaking vs non-breaking changes (CI-friendly)
- `akad check` — parse and validate YAML syntax without touching data; `--strict` fails on unknown keys (typos)
- `akad validate` — run full validation; exit 0 compliant, 1 breach, 2 evaluation error (CI-friendly, `--output json`)
- `akad trace` — export clause-to-rule regulatory traceability matrix (CSV or Markdown)

Continue to [Installation](installation.md) or jump straight to the [Quick Start](quickstart.md).
