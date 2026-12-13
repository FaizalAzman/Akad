# Changelog

All notable changes to this project are documented here. Format loosely follows [Keep a Changelog](https://keepachangelog.com/), versioning follows [Semantic Versioning](https://semver.org/).

## [3.4.0] - 2026-12-13

This release adds the most-requested checks from the 3.2.0 audit: warnings and violation limits, value and distribution checks, failed-row export, PII-aware redaction, a producer schema gate, custom checks, Polars input and evidence reports. Existing contracts keep their meaning. Read **Changed** before upgrading.

### Changed
- **Result format 1.1 (#58).** Adds the clause status `WARN` and the keys `violating_rows`, `total_rows` and `percentage` on checks with a violation limit. `clause_counts` always includes `WARN`. A 1.0 payload still validates against the schema.
- **An unrecognised `AKAD_REDACT_VALUES` value now means `all` (#62).** It used to mean off, so a typo exposed values. `1`/`true`/`yes`/`on` still mean `all`; unset and `0`/`false`/`no`/`off` mean `none`.
- The `[all]` extra now includes `polars`.

### Added
- **Warnings and violation limits per check (#58).** Every check and rule accepts `on_fail: warn`: a failure is reported as `WARN`, logged and listed under `Warnings`, but is not a breach, never raises and leaves the exit code `0`. `schema.on_fail` sets the default for columns. `allowed_values`, `min_value`/`max_value`, `business_rules` and `row_rules` accept `max_violations` or `max_violation_percentage`. `on_fail` is separate from a rule's `severity: soft`.
- **Value checks and text functions (#57).** `quality` entries accept `pattern` (RE2, full match), `min_length`/`max_length` (characters), `unique: true` (NULLs excluded) and `precision`/`scale`. Business rules and SQL rules gain `matches`, `length`, `lower`, `upper`, `trim`, `starts_with` and `ends_with`, with the same results in both engines. Patterns are compiled when the contract loads; an invalid pattern, or one over 1,000 characters, is a load error.
- **Distribution checks (#64).** A new `distribution` section bounds `mean`, `stddev` (sample), `quantiles` (linear interpolation), `distinct_count`, `distinct_ratio` and `sum`, and checks `psi` against reference bins written inline or in a JSON/YAML file that the security policy must allow. NULLs are ignored; a column with no values fails.
- **Failed rows (#59).** `akad validate --failed-rows DIR` (`failed_rows_dir=` in the SDK) writes the rows that failed each row-level check to Parquet or CSV, plus `manifest.json`. Under redaction only row numbers, clause names and rule ids are written unless `--failed-rows-include-values` is given. `DataContractValidator.split(df)` returns `(valid, invalid, result)`.
- **Column classification and targeted redaction (#62).** Columns take `classification: pii | confidential | public`. Redaction modes are `all`, `classified` (masks only values that may come from pii and confidential columns, failing closed) and `none`, set with `redact_values=`, `--redact-mode` or `AKAD_REDACT_VALUES`. `akad infer --classify email=pii` writes no sample values for classified columns.
- **`akad compat` (#63).** Checks a contract's schema against the producer's Parquet footers, Iceberg table schema or SQL columns without reading rows (`akad.check_compatibility()` in Python). A contract's `compatibility: backward | forward | full` makes `akad diff` reject schema changes that break it.
- **Custom checks (#67).** A `custom_checks` section names Python checks by registered type; the contract holds no code. Register with `akad.register_check()` or an `akad.checks` entry point. Parameters are validated when the contract loads. A check that raises or returns malformed results gives an `ERROR` clause and the run continues.
- **Polars input (#61).** `validate_dataframe()` accepts `polars.DataFrame` and `polars.LazyFrame` with the new `[polars]` extra. A `LazyFrame` is collected once, with only the columns and periods the contract reads.
- **Evidence reports (#60).** `akad validate --report evidence.html` (or `.md`) writes a self-contained, escaped report of the run. `--results-dir DIR` writes `<run_id>.json` and `junit.xml` for CI.
- `akad diff` classifies every new key: adding or tightening a check is non-breaking; removing, loosening, `fail` to `warn`, a lowered classification or a changed custom-check parameter is breaking.

### Fixed
- Business-rule `in` / `not in` on Arrow-backed pandas columns treated `-0.0` as different from `0.0`, disagreeing with DuckDB (#110).

## [3.3.0] - 2026-12-13

This release fixes the findings of a production-readiness audit of 3.2.0 (issues #41 to #99): wrong verdicts, security gaps, an unstable result format and slow reads. Several fixes change behaviour. Read **Changed** before upgrading.

### Changed
- **A contract reaches only what the operator allows (#41).** A new operator-side `SecurityPolicy`, which a contract cannot set, governs the readers. **`${VAR}` interpolation is off by default**: allow names with `AKAD_ALLOWED_ENV_VARS` (comma-separated, patterns such as `DB_*`), or a contract that uses `${WAREHOUSE_DSN}` reports `ERROR` with `Refused by the security policy: ... set AKAD_ALLOWED_ENV_VARS=WAREHOUSE_DSN`.
  - Query parameters written in a contract's SQL connection string need `AKAD_ALLOWED_CONNECTION_PARAMS`. Parameters inside an allowed variable's value are the operator's and need no setting.
  - Parquet URI options (`?endpoint_override=...`) and embedded credentials need `AKAD_ALLOW_URI_OPTIONS=1`. `AKAD_ALLOWED_LOCATIONS` optionally limits Parquet locations and SQLite/DuckDB files to path prefixes. Point Akad at S3-compatible storage with `AWS_ENDPOINT_URL` instead.
  - Iceberg `catalog_properties` keys containing `impl` are always refused; connection and credential keys need `AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES=1`. Define catalogs in `.pyiceberg.yaml` and refer to them by `catalog_name`.
  - Pass `policy=SecurityPolicy(...)` to `DataContractValidator` or `akad.validate()` to set it in code. `dataset_location` and reader errors mask credentials. `akad infer --format sql` writes `${DATABASE_URL}` instead of the connection string.
- **Unknown contract keys are errors (#54).** A typo such as `freshnes:` used to disable the check it meant to declare, with only a warning. Loading now fails with the file, key path and closest valid key (`contracts/sales.yaml: freshnes: unknown key; did you mean 'freshness'?`). Pass `strict=False` (`--no-strict` in the CLI) for the old warning.
- **`business_rules` read NULL as `row_rules` do, for every dtype (#44).** A NULL row used to pass `x != 5` or `s not in [...]` with numpy `float64` or `object` columns. A row whose expression is NULL is now a violation in every dtype. Expressions are checked when the contract loads (`akad check` fails on `amount >>> 0` and on `None` literals; write `isnull(x)`). `override_column` accepts only booleans, `1`/`0`, `true`/`false`, `yes`/`no`, `y`/`n`; any other value is `ERROR` (`"N"` used to count as overridden). An empty dataset gives `SKIPPED`. Rule names must be unique across all rule sections. Rules with `tolerance` now apply it (#86).
- **SQL rules handle NULL consistently (#50).** A `sum`, `min` or `max` over rows that are all NULL is NULL and the rule fails (it read as 0); add `null_as_zero: true` to a measure for the old reading. Key joins match NULL to NULL, so a NULL key component is one entity. Aggregate rules grouped by period check batch periods with no rows. `from`, `to` and `allowed_transitions` accept `null`.
- **Division by zero is NULL in every section (#56).** SQL rules gave infinity or NaN (`a / b > 0.5` passed when `b` was 0), and `business_rules` gave infinity or `ERROR`. An assertion that divides by zero is now a violation.
- **`on_error: fail` raises when another clause also fails (#47).** An errored clause used to be returned silently inside a `BREACH` result under `on_breach: warn`.
- **Result format 1.0 (#52, #87).** `ValidationResult.to_dict()` carries `schema_version` (`"1.0"`), `run_id`, `validated_at`, `duration_ms`, `clause_counts` and every clause, and `from_dict()` reads it back. `expected` and `observed` are JSON objects of a fixed shape per clause type (`{"max_percentage": 7.0}` / `{"percentage": 7.0, "count": 7, "total": 100}`) instead of display strings; messages and text output are unchanged. **`akad validate -o json` prints exactly `to_dict()`**: read `overall_status` and `clause_results` instead of `status`, `failed_clauses` and `errored_clauses`. The JSON Schema is `schemas/result-v1.json`; see the new Result format page.
- **Exceptions (#52).** Every Akad exception derives from `akad.AkadError`. `load_contract()` raises `ContractLoadError` (also a `ValueError`) with readable one-line messages instead of `FileNotFoundError`, YAML errors or pydantic `ValidationError`.
- **CLI exit codes (#53).** Every command uses `0` success, `1` breach or breaking change, `2` invalid input or could not evaluate. `akad check` exits `2` (was `1`) for a missing or invalid contract. Unknown option values (`-o xml`) are errors.
- **Periods (#45).** With `--periods`, rows whose period is NULL are checked by schema, quality, business and row rules instead of being dropped; temporal and transition rules compare the first batch period with the one before it; the right side of `exists`, `not_exists`, `lookup` and `when_exists` reads the dataset's whole history. `--periods 2024` at month grain means January to December.
- **Nullable integer dtypes (#48).** Integer and boolean columns from Parquet, Iceberg, SQL and Arrow input arrive as `Int64` / `boolean`, so IDs above 2^53 stay exact.
- **Freshness on numeric columns needs `unit` (#49).** A numeric `check_column` used to be read as nanoseconds since 1970 (a false breach). Set `freshness.unit` (`s`, `ms`, `us`, `ns`); without it the clause is `ERROR`.
- **Volume trend clauses (#46).** A configured trend limit always gives a clause: `SKIPPED` when there is no earlier period or no `periods` section, which `fail_on_skipped` turns into a breach.
- **Dependencies (#55).** Minimum versions are the lowest the suite passes with: pandas 2.2.2, pyarrow 17, pydantic 2.4.2, Typer 0.13, PyIceberg 0.10. pyarrow 26 is allowed. duckdb and pyiceberg gained upper bounds. Python 3.13 and 3.14 are supported.
- Removed the unused `akad.metrics` module, left over from the registry removed in 3.0.0 (#52).

### Security
- **Redaction covers `akad validate` output, logs and exceptions (#42, #87).** With `AKAD_REDACT_VALUES=1` the CLI printed raw values and violating keys and the engine logged raw error text. Now the CLI prints the redacted result (`--redact/--no-redact` overrides the variable), logs carry only Akad's prefix under redaction, `DataContractError.result` is the redacted copy, and passed clauses mask data values too. `validate()` still returns the full result to its caller.
- **The DuckDB rule session is locked down (#43):** no file, network or extension access, time zone UTC (verdicts on tz-aware timestamps no longer depend on the host), settings locked. `AKAD_DUCKDB_MEMORY_LIMIT`, `AKAD_DUCKDB_THREADS` and `AKAD_RULE_TIMEOUT_SECONDS` (or `RuleLimits`) cap it. Expressions with overflowing numbers, more than 10,000 characters or 100 levels, and non-finite tolerances are refused at load.
- **Hostile contract files are refused (#92):** YAML nested deeper than 100 levels, alias expansion beyond 1,000,000 values ("billion laughs") and files over 5 MiB raise `ContractLoadError` instead of exhausting the worker.
- `business_rules` refuse text used with `*` or `%`, which could allocate gigabytes from a few characters (#44). `akad trace` CSV escapes cells that a spreadsheet would run as formulas (#53).
- Release and CI workflows pin every action to a commit SHA, default to read-only permissions, test from the lock file and smoke-test the built wheel before publishing (#55).

### Fixed
- **Periods (#45):** integer periods with a NULL were read as year 0001 (every row vanished); each dataset now has its own batch bounds, so an unrelated dataset no longer changes `continuity` or `requires_run` verdicts; `periods.grain` (`day`, `week`, `month`, `quarter`, `year`) is honoured everywhere instead of everything becoming months; an unreadable period is a `periods` `ERROR` naming the column.
- **Percentages (#46):** limits compare exactly, so 7 nulls in 100 rows pass `max_null_percentage: 7`. The volume trend compares real calendar periods (`2024-10` no longer sorts before `2024-9`), never bridges a missing period, and honours `--periods` under `scope: full`.
- **Parquet and schema (#48):** directory and hive-partitioned datasets work with column pruning (partition keys become columns); a repeated column name fails `schema.duplicate_columns` while every other check still runs; Arrow-backed tz timestamps satisfy `timezone_aware: true`; `akad infer` handles nullable booleans, list/struct and mixed columns, and its contract validates the data it came from.
- **Freshness (#49):** every parseable timestamp format counts (a second text format used to be dropped, giving a false "240h old"); naive and tz-aware mixes are handled; a repeated DST hour is read as the earlier instant instead of being dropped.
- **`akad diff` compares every contract field (#51).** Loosening volume trend limits, freshness settings, `timezone_aware`, `on_error`, anything under `datasets`, or the connection string used to print "No differences detected". A test now fails if a new contract field has no classification.
- **`business_rules` apply `tolerance` (#86)** as `row_rules` do; it was accepted and ignored.
- `lookup` rules number rows by their stable row id; `compare_previous` checks repeated previous rows in its own query (#50). Integer literals beyond +/-(2^127 - 1) and NUL bytes outside strings are refused; a NUL inside a text literal works on DuckDB 1.1 (#56).
- The CLI no longer prints an evaluation error twice, no longer shows tracebacks, and importing `akad.cli` no longer reconfigures `sys.stdout` (#53).

### Added
- **Contract JSON Schema** `schemas/datacontract-v1.json` and `akad schema` (#54): add `# yaml-language-server: $schema=https://raw.githubusercontent.com/FaizalAzman/Akad/main/schemas/datacontract-v1.json` to a contract for completion and typo checks in editors.
- **Result JSON Schema** `schemas/result-v1.json`, `ValidationResult.from_dict()`, and `akad_run_id` / `akad_contract` on every `akad.*` log record (#52).
- CLI: `akad --version`, `akad --log-level`, and on `validate` `--on-breach`, `--on-error`, `--strict/--no-strict`, `--fail-on-skipped`, `--redact/--no-redact` (#42, #53).
- SQL datasets accept an optional `where` filter in the rule expression language, sent as a parameterised query (#73).
- `freshness.unit` (#49), `null_as_zero` on measures (#50), `quarter` grain (#45), `RuleLimits` (#43), `SecurityPolicy` (#41).
- New docs pages: Security model, Result format, Stability and deprecation policy. `Validator`, `ContextValidator`, `DatasetSpec`, `UnknownContractKeyWarning`, `redact_result`, `RuleLimits`, `SecurityPolicy`, `AkadError` and `ContractLoadError` are exported from `akad`.
- Tests: Hypothesis property tests (expression compiler against a three-valued-logic oracle, `business_rules` against `row_rules`, contract loading), CI jobs against real PostgreSQL and MinIO, a scaling test for every SQL rule kind, and a 1M-row performance check. `benchmarks/bench_contract.py` times a contract on seeded data (#56, #72, #94).

### Performance
- **Akad reads only what a contract uses and runs SQL rules on Arrow (#73).** Contracts with SQL rules are now column-pruned, unused `datasets:` entries are not read, `--periods` is pushed down into the Parquet scan, and SQL rules run on Arrow tables instead of pandas copies. At 10M rows the SQL rules take 4.1 s instead of 8.6 s (3.1 GB instead of 5.0 GB peak), and checking one month of 12 with a full contract takes 2.6 s instead of 7.9 s.
- The schema checks are about 2x faster (no per-value Python loops), quality statistics are computed once per column, Arrow input is pruned (#72), and period columns are parsed once per distinct value (#45).

## [3.2.0] - 2026-12-13

### Added
- **`business_rules` can report the violating rows (#31).** A business rule used to report only a count ("violated by 1 row(s)"). It can now declare `key`, the column(s) that identify a row, and the failed clause then lists the violating rows as `violating_keys`, as `row_rules` already do:
  ```yaml
  business_rules:
    - name: positive_amount
      expression: "amount > 0"
      key: [sale_id]
  ```
  - The keys are distinct and sorted, and capped at 20 per rule (`max_keys=` on `DataContractValidator`, 0 for all). Redaction masks them.
  - A missing key column gives an `ERROR` clause.
  - Key columns survive Parquet column pruning. `akad diff` reports a changed key as non-breaking.
  - Contracts without `key` behave and serialise exactly as before.

## [3.1.0] - 2026-12-13

### Changed
- **Gate exceptions name the clauses that caused them (#30).** `DataContractBreachError` used to say only `Contract "daily_sales_silver" breached. 4 clause(s) failed.`, which is all an orchestrator log shows. It now lists them by clause type and target: `... 4 clause(s) failed: schema.allowed_values(currency_code), quality.duplicate_percentage(sale_id), quality.min_value(amount), business_rule(positive_amount).` The text starts as before, so code that matches the old prefix keeps working.
  - Errored clauses are listed too (`; 1 clause(s) errored: business_rule.error(broken)`), and so are skipped clauses when `fail_on_skipped=True` caused the breach.
  - `DataContractEvaluationError` names the errored clauses. A run-level error is quoted as before, and with `redact_values=True` its exception detail is masked.
  - Lists are capped at ten names ("and N more"). Clause names come from the contract, never from the data, so the text is safe to log with redaction on.

## [3.0.1] - 2026-12-13

### Fixed
- **Redaction no longer leaks values through messages (#29).** With `redact_values=True` or `AKAD_REDACT_VALUES=1`, `redact_result()` masked `observed` and `violating_keys`, but kept each failed clause's `message`, which repeats the observed value (`contains values not in allowed list: ['INVALID_CCY']`, `min value -250.0 is below 0.01`). It also kept the exception text of errored clauses and of a run-level error, which can quote cell values. Now:
  - a failed clause's message is rebuilt from what the contract says: `quality.min_value on "amount" failed: expected >= 0.01 (observed values redacted)`;
  - an errored clause's `observed` and `message` are masked: `business_rule.error on "r1" could not be evaluated (details redacted)`;
  - a run-level `error_message` keeps Akad's own prefix (`Failed to read dataset: [REDACTED]`).
  - Clause type, target, expected value, rule id and source clauses stay, so a redacted failure can still be diagnosed. The unredacted result is unchanged: it is still returned by `validate()` and carried on `DataContractError.result`.

## [3.0.0] - 2026-12-13

### Removed (Breaking)
- **Removed Registry, Observability Dashboard, and Built-in Notifications:**
  - Removed the FastAPI Registry server (`registry/`), Alembic migrations (`alembic.ini`), `RegistryClient` (`akad/registry_client.py`), and CLI commands `publish`, `list`, `history` (plus `--registry-url`/`--token` flags). Manage contracts in Git or S3 with `akad check --strict` and `akad diff`.
  - Removed the FastAPI + Jinja2 Observability Dashboard (`dashboard/`) and Docker lab/compose files (`lab/`, `Dockerfile.*`, `docker-compose.yml`).
  - Removed built-in Webhook and SMTP Email notifiers (`akad/notifier.py`, `akad/notifiers/`, `DataContract.notifications`). Use your orchestrator's alerting or pass `on_breach_callback` to `DataContractValidator`.
  - Dropped `httpx` from core dependencies and removed `registry`/`dashboard` top-level packages from the wheel (`include = ["akad*"]` only).

## [2.16.0] - 2026-12-13

### Changed
- **Packaging, Python 3.11+, CI matrix, `py.typed`, and public `__all__` (#28):**
  - Lowered `requires-python` to `>=3.11` (supporting AWS Glue 5.x and managed Airflow) and added upper major-version bounds on core dependencies.
  - Added PEP 561 `akad/py.typed` marker and exported all documented public APIs in `akad.__all__`.
  - Expanded `.github/workflows/ci.yml` to a multi-OS (`ubuntu-latest`, `windows-latest`) × Python (`3.11`, `3.12`) matrix with an enforced `--cov-fail-under=85` coverage gate and dedicated Postgres migration & security lint jobs.

## [2.15.0] - 2026-12-13

### Added
- **Expanded contract format & differ coverage (#27):**
  - Added `long`, `array`, and `struct` column types to `ColumnType` and `SchemaValidator`.
  - Expanded `PeriodsSpec.grain` to support `"month"`, `"day"`, `"week"`, and `"year"`.
  - Added relative/trend volume checks (`VolumeSpec.max_drop_percentage` and `max_spike_percentage`).
  - Enforced Semantic Versioning locally on `MetadataSpec.version`.
  - Updated `akad.differ` to detect `on_breach` loosening (`fail` → `warn`), `schema.enforce_no_extra_columns` loosening (`True` → `False`), and `dataset` target changes (`format`, `location`, `table_name`) as `BREAKING`.

## [2.14.0] - 2026-12-13

### Added
- **Parquet column pruning, filter pushdown, and reduced memory copies (#13):**
  - Added `engine.required_columns()` to compute the minimal column set needed by a contract and automatically push column pruning into `ParquetReader.read()` (while keeping `enforce_no_extra_columns` and missing-column checks intact).
  - Added `ParquetReader.read_arrow()` (with `columns` and `filters` pushdown) and `ParquetReader.read_metadata_row_count()` (O(1) footer metadata read).
  - Switched `RuleContext` frame preparation to shallow copy (`frame.copy(deep=False)`) to avoid duplicating column buffers in memory.

## [2.13.0] - 2026-12-13

### Added
- **Pluggable reader registry, S3-native Parquet, and Apache Iceberg reader (#14):**
  - Added `akad.readers.registry` (`register_reader`, `unregister_reader`, `get_reader`, `registered_formats`) so custom dataset formats plug into `DatasetSpec` and `engine.validate()` without core edits.
  - Updated `ParquetReader.read()` to resolve remote URIs (`s3://`, `gs://`, `abfs://`) via `pyarrow.fs.FileSystem.from_uri()` with optional `columns` and `filters` pushdown.
  - Added `IcebergReader` (`format: iceberg`, optional `pip install akad-framework[iceberg]`) with `catalog_name`/`catalog_properties` on `DatasetSpec` and snapshot-timestamp freshness.

## [2.12.0] - 2026-12-13

### Added
- **Gated in-memory validation & PyArrow support (#15):**
  - `DataContractValidator.validate_dataframe()` runs the full production gate lifecycle (notifications, registry posting, redaction, `run_id`, and `on_breach`/`on_error` exceptions) on in-memory tables.
  - Both `engine.validate_dataframe()` and `DataContractValidator.validate_dataframe()` now accept `pyarrow.Table` and `pyarrow.RecordBatch` in addition to pandas DataFrames.

## [2.11.0] - 2026-12-13

### Added
- **RBAC, scoped tokens, Dashboard auth, and contract SHA-256 hashes (#22):**
  - `AKAD_API_TOKENS_JSON` supports named identities with cumulative roles (`reader` < `reporter` < `publisher` < `admin`), per-token revocation (`revoked: true`), and structured `AUDIT` logs on publish/purge.
  - Added Bearer (`AKAD_DASHBOARD_TOKEN`) and Basic (`AKAD_DASHBOARD_AUTH`) authentication middleware to the Dashboard.
  - Exposed canonical `content_sha256` on `ContractDetail` and `X-Contract-SHA256` response headers on publish/get for tamper detection.

## [2.10.0] - 2026-12-13

### Added
- **Observability (#26):**
  - Added structured logging across `akad.engine` and `akad.sdk`, `run_id` and `duration_ms` on `ValidationResult`, and lightweight operational counters in `akad.metrics` exposed via `GET /metrics` in the Registry.
  - Registry authentication failures are now logged at `WARNING` level and counted under `registry.auth_failures`.

### Fixed
- **SQLReader engine disposal & schema-qualified tables (#26):** `SQLReader.read()` and `get_last_modified()` now dispose SQLAlchemy engines in `finally:` blocks and properly handle schema-qualified table names (`schema.table`).

## [2.9.0] - 2026-12-13

### Added
- **Registry operational hardening (#25):**
  - Request payload size limit middleware (`AKAD_MAX_BODY_BYTES`, default 2 MiB → `413`).
  - Pagination (`limit`, `offset`) on `GET /contracts/`, `GET /contracts/{name}/versions`, `GET /validation-results/`, and Dashboard `/breaches`.
  - Result retention cleanup endpoint `DELETE /validation-results/purge?older_than_days=90`.
  - Opt-in `AKAD_AUTO_MIGRATE=0` and `AKAD_REQUIRE_DATABASE_URL=1` operational toggles, plus `pool_pre_ping=True`.

### Fixed
- **Registry health, idempotency, and publishing semantics (#25):**
  - `GET /health/` now returns HTTP `503` when the database is unreachable.
  - `POST /validation-results/` validates `overall_status` (`COMPLIANT | BREACH | ERROR`) and deduplicates identical retry submissions (`200`).
  - `POST /contracts/` handles concurrent same-version publishes idempotently (`200`) instead of spurious `409`, and uses SemVer ordering so publishing an older version does not downgrade `current` (unless `promote=true`).

## [2.8.0] - 2026-12-13

### Added
- **Registry client resilience & non-silent result posting (#24):** `RegistryClient` now retries transient transport/429/5xx errors with exponential backoff (`max_retries`, `backoff_base`), supports an optional in-memory TTL contract cache (`cache_ttl_seconds`), and returns `bool` from `post_validation_result()` with opt-in `strict_results` / `raise_on_error=True`.
- **Alert retry & deduplication (#24):** `WebhookNotifier` retries transient delivery failures with backoff, and `dispatch_notifications()` supports cooldown-based alert deduplication (`dedup_window_seconds` / `AKAD_ALERT_DEDUP_SECONDS`).

## [2.7.0] - 2026-12-13

### Security
- **Secret interpolation & redaction (#23):** Added `akad.secrets` (`resolve_env_vars`, `validate_webhook_url`, `redact_result`) supporting `${ENV_VAR}` interpolation in SQL `connection_string` and webhook URL/headers, SSRF blocking on private/loopback webhook targets (with optional `AKAD_WEBHOOK_ALLOWLIST`), and opt-in redaction (`redact_values=True` / `AKAD_REDACT_VALUES=1`) of violating keys and observed breach values.
- **SMTP TLS & missing password hardening (#23):** `EmailNotifier` now passes `ssl.create_default_context()` to `starttls()`, enforces a 15s socket timeout, and skips with a warning if `smtp_password_env` is unset instead of sending an empty password.
- **Container, Compose, Registry & Dashboard hardening (#23):**
  - Removed hardcoded DB password, fallback API tokens, and public Postgres port exposure from `docker-compose.yml`.
  - Pinned `python:3.12.10-slim` and switched to non-root `USER akad` across all Dockerfiles (and fixed `Dockerfile.dashboard` to install `akad`).
  - Added security headers middleware (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `CSP`) to Registry and Dashboard, removed external CDN script from `dashboard/templates/base.html`, sanitized error responses in `/health/` and Dashboard, and URL-encoded contract names in Dashboard requests.

## [2.6.0] - 2026-12-13

### Added
- **Fail-closed gate controls (#16):**
  - `DataContract.on_error` (`"warn" | "fail" | None`) to enforce failing on evaluation errors independently of `on_breach`.
  - `DataContractValidator(..., on_breach=..., on_error=..., fail_on_skipped=..., strict=...)` overrides for pipeline gates.
  - `load_contract(..., strict=True)` to reject unknown contract keys with `ValueError`.
  - `fail_on_skipped=True` on `validate()` / `validate_dataframe()` so any `SKIPPED` clause produces a `BREACH`.

### Fixed
- **Gate bypass fixes (#16):**
  - Passing `periods=` when the contract has no `periods` section or the period column is missing now returns `ERROR` instead of silently validating the unfiltered DataFrame.
  - Quality rules targeting a missing column now return `FAIL` instead of `SKIPPED`, and zero-row datasets emit an explicit `SKIPPED` clause instead of no clause.
  - Unknown contract keys with `null` values now emit `UnknownContractKeyWarning` (while keeping the three legacy removed registry fields silent when `null`).

## [2.5.0] - 2026-12-13

### Added
- **Typed `allowed_values` (#20):** `ColumnSpec.allowed_values` now accepts `str | int | float | bool` values instead of strings only.
- **`VolumeSpec.scope` (#20):** Volume bounds default to `scope: full` (evaluated against the full dataset before period filtering); set `scope: filtered` to apply bounds to the period-filtered slice.
- **`col('name')` expression helper (#20):** Reference column names containing spaces or hyphens in both `business_rules` and SQL-compiled rules (`col('prefix', 'name')`).

### Fixed
- **Quality & row-rule edge cases (#20):**
  - `min_value` / `max_value` on an all-null column now returns `SKIPPED` instead of `FAIL`, and non-numeric/incomparable columns return a per-rule `ERROR` instead of crashing the validator.
  - `max_duplicate_percentage` now ignores null values (`series.dropna().duplicated()`) instead of inflating duplicate rates on nullable columns.
  - Case-insensitive column name collisions in DuckDB rule contexts now fail clearly with a load error instead of silently colliding.
  - Keyless `row_rules` now report deterministic 1-based source row numbers (`__akad_row`) instead of unstable `ROW_NUMBER() OVER ()`.

## [2.4.0] - 2026-12-13

### Added
- **Remote Parquet/S3 last-modified lookup (#18):** `ParquetReader.get_last_modified()` now uses `pyarrow.fs.FileSystem.from_uri()` for remote URIs (`s3://`, `gs://`, etc.) and supports local Parquet directories.
- **Source timezone & future-skew controls on `FreshnessSpec` (#18):** Added optional `timezone` (IANA name to localize naive timestamps before UTC conversion) and `max_future_skew_minutes` (default `5.0`, omitted when default).

### Fixed
- **Freshness checks fail closed (#18):**
  - Unverifiable freshness (no `check_column` and no `last_modified`, or unparseable timestamps) now returns `ERROR` instead of `SKIPPED` (which previously counted as `COMPLIANT`).
  - Missing `check_column` now returns `FAIL` instead of silently falling back to file modified time.
  - Future-dated rows beyond `max_future_skew_minutes` are excluded from `max()` so a single future timestamp can no longer mask stale data (and all-future datasets fail).

## [2.3.0] - 2026-12-13

### Added
- **Optional `timezone_aware` constraint on `ColumnSpec` (#19):** `timestamp` columns can now declare `timezone_aware: true` or `timezone_aware: false` to enforce timezone-aware vs. naive `datetime64` dtypes (omitted from dumps when unset for backward compatibility).

### Fixed
- **Tightened schema type checks & nullable boolean support (#19):**
  - `string` now validates that `object`-dtype columns contain actual `str` values (rejecting dicts, lists, Decimals, etc.).
  - `boolean` now accepts Parquet nullable boolean columns that `pyarrow.to_pandas()` converts to `object` dtype of `bool`/`None` (while rejecting integer objects).
  - `integer` only accepts `float64` whole-number columns when nulls are present (pandas null-promotion); non-null `float64([1.0, 2.0])` now fails.
  - `decimal` no longer accepts binary `float64` columns (requires `Decimal` objects or Arrow `decimal*` dtype).

## [2.2.2] - 2026-12-13

### Security
- **Removed `pandas.DataFrame.eval()` from `business_rules` (#21):** Replaced `df.eval(..., engine="python")` with a strict whitelist AST evaluator (`_SafeBusinessExprEvaluator`) that blocks `@` local/global access, dunder attribute traversal, and arbitrary Series methods while keeping full compatibility with existing column comparisons, boolean logic, `.isnull()`/`.notnull()`, and adding `isnull()`, `notnull()`, `coalesce()`, `abs()`, `in`/`not in`, and chained comparisons.

### Fixed
- **Nullable `pd.NA` in `business_rules` (#21):** Assertions evaluating to `pd.NA` (e.g., on nullable `Int64`/`boolean` Series) previously returned `PASS` because `(~mask).sum()` ignored `NA`. They now fail closed (`mask.fillna(False).astype(bool)`), matching `row_rules` and SQL semantics.

## [2.2.1] - 2026-12-13

### Fixed
- **Notifier failure isolation (#17):** `dispatch_notifications()` now catches and logs exceptions per notifier so a failing custom notifier never blocks subsequent notifiers, skips registry result posting, or replaces `DataContractBreachError`/`DataContractEvaluationError`.

## [2.2.0] - 2026-12-05

### Added
- **Row rules** (`row_rules`): a row-level rule with an optional `where` guard and an `expect` assertion, compiled to SQL like the other rule sections. It follows the NULL rule (a NULL guard selects nothing, a NULL assertion is a violation), accepts `tolerance`, `severity: soft` with `override_column`, effective dates and `source`, and reports the violating rows by key, or by row number when the dataset has no key.
- **Expression functions** `min(a, b, ...)`, `max(a, b, ...)`, `round(x, n)` and `add_months(d, n)`. `min` and `max` are NULL if any argument is NULL.
- `akad trace` and `akad diff` cover `row_rules`.

### Changed
- A rule's `tolerance` now applies to comparisons of numbers only. A comparison of text, truth values or dates in the same assertion is compiled as written. Before, such a rule stopped with an error.

### Fixed
- Passing a further dataset under the alias `snapshot` silently replaced the primary dataset. It is now refused with an error.
- The `not_exists` example in the rule documentation skipped rows with an empty flag; the guard now spells the empty case out.

`business_rules` are unchanged: contracts and stored results of release 2.0 and 2.1 behave as before.

## [2.1.0] - 2026-12-05

### Added
- **Aggregate rules** (`aggregate_rules`): `sum`, `count`, `min` and `max` measures per group with an `expect` assertion, and `unique` for compound keys.
- **Reconciliation rules** (`reconciliation_rules`): `equal` and `compare` totals across datasets, `exists` and `not_exists` row matching, and per-row `lookup` measures from other datasets.
- **Temporal rules** (`temporal_rules`): `continuity`, `compare_previous` (current row against the same key one month earlier) and `max_run`.
- **Transition rules** (`transition_rules`): forbidden or conditional changes of a state column between months (`forbid`, `requires`, `requires_run`, `when_exists`), and `allowed_transitions`.
- **Multi-dataset contracts and reporting periods**: `datasets` names further datasets, `periods` names the month column and the entity key of each dataset.
- **Rule sources**: `source` on every rule (including `business_rules`) records the clause it enforces and how well that is evidenced (`VERIFIED`, `SECONDARY`, `UNVERIFIED-NUM`, `INFERRED`). Rules also accept `severity: soft` with `override_column`, `effective_from`/`effective_to` and `tolerance`.
- **Expression language** for the new rules: a whitelist of operators and seven functions (`period_of`, `period_end`, `days_in_period`, `days_between`, `isnull`, `notnull`, `coalesce`), compiled to SQL. Contract text is never executed.
- **`akad trace`** writes the clause-to-rule matrix as CSV or Markdown; rules without a source are listed as `NO-SOURCE`.
- **`akad validate --periods` and `--max-keys`**, and `periods` and `max_keys` on `DataContractValidator`, choose the months to check and cap the violating keys reported per rule.
- `ClauseResult` has optional `rule_id`, `source` and `violating_keys` (sorted, capped by `max_keys`).
- `akad diff` and `akad.differ` compare the new sections, `datasets` and `periods`, and the enforcement fields of business rules.
- New docs page "Rules across tables and months" and the example contract `contracts/example_financing_book.yaml`.
- Optional extra `akad-framework[rules]` (DuckDB).

### Changed
- The registry stores the optional clause-result fields (`rule_id`, `source`, `violating_keys`) as part of the validation result.
- `akad validate` reads the further `datasets` only when the contract has a rule that needs them.

### Compatibility
Contracts without the new sections follow the previous code path. Their validation results and their published JSON are unchanged. DuckDB is only needed for the new rule sections.

## [2.0.0] - 2026-09-27

Only registry deployments are affected. Pipelines that validate without a registry need no changes. See [Upgrading from 1.x](https://faizalazman.github.io/Akad/registry/#upgrading-from-1x) for the rollout order.

### Breaking (registry)
- **Registry writes need an API token.** `POST /contracts/` and `POST /validation-results/` require `Authorization: Bearer <token>`, checked against `AKAD_API_TOKENS` (comma-separated). With no tokens configured, writes are refused. Clients send `$AKAD_API_TOKEN`, or `--token` on the CLI, or `registry_token=` on `DataContractValidator`. Set `AKAD_REGISTRY_READS_REQUIRE_AUTH=true` to require a token for reads too. A pipeline posting a result without a valid token still completes its run, with a warning.
- **Published contract versions are immutable.** Re-publishing identical content returns `200` without creating a row. Different content under an existing version returns `409`. Versions must be semver, and must match the contract's `metadata`.

### Fixed
- Two concurrent publishes of the same contract could both end up current. One current version per contract is now enforced by a database index.

### Added
- Alembic schema migrations, run automatically on registry startup. Databases created by earlier registries are adopted in place. If they contain the same version published twice, the migration stops, lists the duplicates, and deletes nothing. On PostgreSQL, a lock makes simultaneous startups (several workers or replicas) take turns.
- `RegistryClient.publish_contract` returns `True` when it created the version and `False` for an identical re-publish. `akad publish` reports the latter as "Already published … nothing changed".
- "Running the Registry" docs page covering auth, versions and migrations.
- CI runs the migration tests against PostgreSQL as well as SQLite.

### Also in the v2.0.0 tag

The `v2.0.0` tag points at `30acf74`, the last commit on 2.0.0. It also contains these fixes from PR #12, merged the same day after the release commit. 2.0.0 was not published to PyPI; these changes first reached PyPI in 2.1.0.

#### Fixed
- **Typos in contracts no longer disappear silently.** A contract key Akad doesn't recognise (such as `freshnes:` or `max_null_percentag:`) used to be dropped without a word, so the rule it declared wasn't enforced and `akad check` still reported the contract as valid. Loading such a contract now emits an `UnknownContractKeyWarning` naming the key and the section it's in. `akad check` and `akad validate` print these warnings, and `akad check --strict` fails on them. Unknown keys will be an error in the next major version.
- **Error notifications are no longer labelled as breaches.** When a contract couldn't be evaluated, the webhook event was `DATA_CONTRACT_BREACH` and the email said `[Akad BREACH]` with "Failed Clauses (0)" and no reason. The webhook event is now `DATA_CONTRACT_ERROR` for errors, and the payload adds `overall_status`, `error_message` and `errored_clauses`. Each clause now also carries its `status`. The email subject and body name the status and include the error.
- **`akad history` escapes the contract name.** It was pasted into the query string as-is, so a name containing `&` or a space asked for the wrong thing. `akad list` and `akad history` now go through `RegistryClient`.
- **`contract_to_yaml_dict` keeps every section.** It copied fields by hand and dropped freshness, notifications, consumers, tags and descriptions.
- The registry's detail endpoints no longer overwrite the database row's JSON text with a parsed dict to build the response.

#### Added
- `RegistryClient.list_contracts()` and `RegistryClient.list_validation_results(contract_name=None, limit=50)`.

#### Removed
- Contract fields that were accepted but never used: `dataset.catalog_uri`, `dataset.catalog_type`, `dataset.namespace` and `consumers[].slack_webhook`. Contracts that set them still load, with an unknown-key warning.

## [1.4.0] - 2026-09-27

### Fixed
- **Validation fails closed.** When the contract couldn't be evaluated (unreadable dataset, erroring rule) the result is `ERROR`. Previously that passed silently: `akad validate` exited `0` and the SDK returned normally even under `on_breach: fail`. Now `on_breach: fail` raises the new `DataContractEvaluationError`, and `akad validate` exits `2` in either mode and prints the reason. `--output json` gains `error_message` and `errored_clauses`.
- **`decimal` and `date` columns from Parquet now pass their type checks.** pyarrow reads `decimal128` and `date32` into pandas as object columns of `Decimal` / `date` values, which always failed. Arrow-backed decimal columns (`pd.ArrowDtype`) are accepted too, and `akad infer` now infers `decimal` and `date` for these columns instead of `string`.
- **`akad publish` no longer reports success when publishing failed.** `RegistryClient.publish_contract` raises on connection errors and non-2xx responses instead of logging a warning, and the CLI exits `1` with the registry's response. `post_validation_result` still only warns, so a registry outage never breaks a pipeline run.

### Added
- `DataContractError` base class (exported from `akad`), with `DataContractBreachError` and `DataContractEvaluationError` as subclasses. Existing `except DataContractBreachError` handlers keep working.
- `ValidationResult.errored_clauses`.

## [1.3.0] - 2026-06-24

### Added
- `business_rules` contract section — cross-column and conditional checks that column-level Schema/Quality rules can't express (e.g. `status != 'COMPLETED' or ship_date.notnull()`, `end_date >= start_date`). Backed by pandas' own restricted expression evaluator (`df.eval(..., engine="python")`), not Python's `eval()` — no access to builtins, imports, or arbitrary function calls. A malformed expression becomes an `ERROR` clause rather than crashing the run.
- `akad diff` now understands `business_rules`: a removed rule is breaking, an added rule is non-breaking, and a changed expression is conservatively always breaking (strictness can't be inferred statically from arbitrary code).
- `akad.profiler.contract_to_yaml_dict()` now also serializes `business_rules` when present, for round-trip completeness (note: `akad infer` itself never generates business rules — there's no reliable way to derive cross-column logic from a data sample).

## [1.2.1] - 2026-06-23

Code-quality hardening pass — no new features, no behavior changes for existing users.

### Changed
- Expanded the `ruff` lint ruleset to include security (`S`), performance (`PERF`), unused-argument (`ARG`), complexity (`C901`), naming (`N`), pathlib (`PTH`), and ruff-specific (`RUF`) checks, with a per-path exception for `tests/` where bare `assert` and placeholder `/tmp/...` paths are the established idiom, not a real risk
- `DataContract.api_version` renamed from `apiVersion` (still aliased to the `apiVersion` YAML key — the contract format on disk is unchanged) for consistency with every other snake_case field, mirroring the existing `schema_`/`schema` alias
- `SQLReader.get_last_modified()` now quotes the dynamic column/table identifiers through SQLAlchemy's own `identifier_preparer` instead of raw f-string interpolation, and gained an explicit guard for a missing `table_name`
- Reduced `akad cli.py`'s `diff` command below the complexity threshold by extracting its argument-validation/loading logic into `_load_diff_contracts()`
- Various conciseness fixes surfaced by the expanded linting: comprehensions instead of manual append loops in `akad.differ` and the email notifier, `next()` instead of a single-element list slice in tests, dead `contract` parameter removed from `_build_email_body()`

## [1.2.0] - 2026-06-23

### Added
- `akad diff` CLI command — compares two contract versions (two local files, or two versions already published to the registry) and classifies every change as breaking or non-breaking for a consumer relying on the old contract
- `akad.differ` module exposing `diff_contracts()` for programmatic use
- `RegistryClient.get_contract_version(name, version)` — fetch a specific historical contract version, not just the current one

### Fixed
- CLI commands using the ✓/✗ status icons (`validate`, `check`, `history`, `diff`) could crash with `UnicodeEncodeError` on a non-UTF-8 console (e.g. the `cp1252` default on many Windows setups); output is now forced to UTF-8

## [1.1.0] - 2026-06-23

### Added
- `akad infer` CLI command — profiles an existing dataset (Parquet or SQL) and scaffolds a starter contract YAML, with inferred schema, volume, and quality rules
- `akad.profiler` module exposing `profile_dataframe()` and `generate_contract()` for programmatic use

## [1.0.0] - 2026-06-23

Initial release as `akad-framework`, renamed from the earlier `datacontract-framework` prototype.

### Added
- Core validation engine: schema, freshness, volume, and quality checks against Parquet and SQL datasets
- `DataContractValidator` SDK with file-based and registry-based contract loading
- FastAPI contract registry with PostgreSQL/SQLite backend
- FastAPI + Jinja2 + Tailwind observability dashboard
- Webhook and email breach notifiers
- `akad` CLI: `check`, `publish`, `validate`, `list`, `history`
- CI/CD pipeline: tests + lint (ruff) + type checks (mypy) on every push, tag-triggered PyPI publish via Trusted Publishing
- MkDocs Material documentation site
