# Architecture

Akad is a zero-infrastructure Python library and CLI embedded directly into your data pipeline or CI job — no separate server, database, or dashboard to host.

```mermaid
flowchart TD
    subgraph Pipeline["Producer Pipeline — Airflow / Glue / CI / Script"]
        SDK["Akad SDK<br/>DataContractValidator"]
    end

    YAML[("Contract YAML<br/>Git / local / S3")]
    SDK -- "contract_path=" --> YAML

    subgraph Engine["Validation Engine"]
        Readers["Pluggable Readers<br/>Parquet (Local/S3) · SQL · Iceberg · Custom"]
        Validators["Validators<br/>Schema · Freshness · Volume · Quality · Business Rules"]
        Context["DuckDB Rule Context<br/>Row · Aggregate · Reconciliation · Temporal · Transition"]
        Readers --> Validators --> Context
    end

    SDK --> Engine
    SDK -- "optional callback" --> Alert["Orchestrator / Custom Callback"]
    SDK -- "on_breach: fail" --> Gate["Halt Pipeline"]
```

## Components

### SDK (`akad.sdk`)

`DataContractValidator` loads a contract (from a YAML path or a pre-loaded `DataContract`), runs it through the validation engine (against storage via `.validate()` or in-memory DataFrame/Arrow via `.validate_dataframe()`), attaches `run_id` and `duration_ms`, optionally invokes an isolated `on_breach_callback`, and enforces `on_breach` / `on_error`.

### Validation Engine (`akad.engine`)

Orchestrates three pluggable layers:

- **Pluggable Readers** (`akad.readers`) — built-in `ParquetReader` (local + S3/remote via `pyarrow.fs`, with automatic column pruning and filter pushdown), `SQLReader` (`${ENV_VAR}` interpolation, schema-qualified tables, proper engine disposal), and `IcebergReader` (`pyiceberg`). Register custom formats via `akad.register_reader(fmt, cls)`.
- **Row/Column Validators** (`akad.validators`) — `SchemaValidator`, `FreshnessValidator`, `VolumeValidator`, `QualityValidator`, and `BusinessRuleValidator` (backed by a strict whitelist AST evaluator — never `eval()` or `df.eval()`).
- **DuckDB Context Validators** (`akad.rules`) — contracts with `row_rules`, `aggregate_rules`, `reconciliation_rules`, `temporal_rules`, or `transition_rules` compile expressions via a whitelist AST compiler (`akad.rules.expr`) to SQL on an in-process DuckDB connection and return deterministic violating keys.

A validator is never allowed to crash the run: exceptions are caught and converted into `ERROR` clause results, so one buggy custom rule can't take down the whole validation.

### Profiler (`akad.profiler`)

Dev-time tool used by `akad infer`. Profiles a dataset to scaffold a starter contract YAML with inferred column types, `allowed_values`, quality rules, and volume bounds.

### Differ (`akad.differ`)

Pure, I/O-free contract comparison used by `akad diff`. Classifies every change between two `DataContract` versions as `BREAKING` (loosening a guarantee, changing `on_breach` from `fail` to `warn`, relaxing `enforce_no_extra_columns`, changing dataset targets) or `NON_BREAKING` (tightening a guarantee).

### Trace (`akad.trace`)

Exports the clause-to-rule regulatory traceability matrix (`akad trace --format csv|md`).

## Design decisions worth knowing

- **`on_breach` & `on_error`** — `on_breach: warn` detects breaches while letting the pipeline continue; `on_breach: fail` raises `DataContractBreachError`. `on_error: fail` raises `DataContractEvaluationError` on unreadable datasets or errored rules independently of `on_breach`.
- **Fail closed** — `NA` in business/row assertions is a violation, missing `periods` columns return `ERROR`, unverifiable freshness returns `ERROR`, and `fail_on_skipped=True` treats any `SKIPPED` clause as a breach.
- **Git over bespoke registry** — versioning contracts in Git/S3 with `akad check --strict` and `akad diff` provides immutability, RBAC, PR review, and audit logs without operating a separate server.
