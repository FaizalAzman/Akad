---
title: "Contract Reference"
description: "Every key of the contract YAML."
---

This reference documents every top-level key in an Akad data contract YAML file.

<Callout type="warn" title="Unknown keys are errors (since 3.3.0)">

A key Akad does not recognise is usually a typo, such as `freshnes:` or `max_null_percentag:`, and the rule it was meant to declare would not be enforced. Since 3.3.0, loading such a contract fails: `load_contract()`, `DataContractValidator(contract_path=...)`, `akad check`, `akad validate`, `akad diff` and `akad trace` all stop with an error. Before 3.3.0 Akad printed a warning and carried on. The error names the file, the key path and the closest valid key:

```text
contracts/sales.yaml: freshnes: unknown key; did you mean 'freshness'?
contracts/sales.yaml: schema.columns[1].nulable: unknown key; did you mean 'nullable'?
Unknown keys are errors since Akad 3.3.0. Fix or remove them, or pass strict=False to load_contract() or DataContractValidator() (--no-strict in the CLI) to only warn about them.
```

To go back to warnings while you fix a contract, pass `strict=False`: `load_contract(path, strict=False)` or `DataContractValidator(contract_path=path, strict=False)`, or `--no-strict` on the command line (`akad check --no-strict -c contract.yaml`). Each unknown key then raises an `UnknownContractKeyWarning` that names the file and the key path, and the key is ignored. A `DataContract` built from a Python dict (`DataContract.model_validate(...)`) still only warns.

</Callout>

## Editor support: the JSON Schema

Akad publishes a JSON Schema of the contract format, [`schemas/datacontract-v1.json`](https://github.com/FaizalAzman/Akad/blob/main/schemas/datacontract-v1.json), generated from the contract model. Put this line at the top of a contract and editors that use yaml-language-server (the YAML extension for VS Code, JetBrains IDEs, Neovim) complete keys, show allowed values and underline typos as you type:

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/FaizalAzman/Akad/main/schemas/datacontract-v1.json
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: daily_sales
  version: "1.0.0"
  owner: {team: Data Engineering, email: data@example.com}
dataset:
  format: parquet
  location: /data/sales/daily.parquet
```

The schema is also installed with Akad: `akad schema` prints it (`akad schema -o datacontract-v1.json` writes it to a file), `akad.schema.load_contract_schema()` returns it, and `akad.schema.contract_json_schema()` builds it from the model. Use it to check contracts in CI with any JSON Schema validator. It checks structure (keys, types, allowed values); rule expressions, unique rule names and registered dataset formats are checked only by `akad check`.

## Load errors

`load_contract()` raises `ContractLoadError` (also a `ValueError`) with one line per problem, `<file>: <key path>: <what is wrong>`:

```text
contracts/sales.yaml: metadata.version: expected a semantic version such as 1.0.0 (MAJOR.MINOR.PATCH); got '1.0'
contracts/sales.yaml: schema.columns[2].type: expected one of string, integer, long, float, boolean, date, timestamp, decimal, array, struct; got 'strng'
contracts/sales.yaml: quality: expected a list; got a mapping
```

A YAML syntax error gives the line and column (`contracts/sales.yaml: line 5, column 11: not valid YAML: mapping values are not allowed here`). An empty file, or a file whose top level is not a mapping, gets its own message. The underlying `pydantic.ValidationError` or `yaml.YAMLError` is the exception's `__cause__`.

A file larger than 5 MiB, nested more than 100 levels deep, or whose YAML aliases (`*name`) expand it to more than 1,000,000 values is refused before validation (`contracts/sales.yaml: line 3, column 9: the contract is nested too deeply (more than 100 levels of mappings and lists; ...)`); see [Contract files](./security.mdx#contract-files) for the limits. Ordinary anchors, aliases and merge keys (`<<: *defaults`) work as usual.

## `apiVersion`

`apiVersion` names the version of the contract format. Akad reads `datacontract/v1`, and any other value is refused with the list of versions this release supports (`akad.contract_loader.SUPPORTED_API_VERSIONS`). A future format version will be added next to v1 and both will load; see [Stability and deprecation](./stability.mdx).

## Full example

```yaml
apiVersion: datacontract/v1
kind: DataContract

metadata:
  name: daily_sales          # unique identifier
  version: "1.0.0"           # semantic version
  owner:
    team: Data Engineering
    email: data@example.com
  tags: [sales, daily]

dataset:
  format: parquet             # parquet | sql | iceberg
  location: /data/sales/daily.parquet

  # SQL datasets:
  # format: sql
  # connection_string: ${WAREHOUSE_DSN}   # needs AKAD_ALLOWED_ENV_VARS=WAREHOUSE_DSN on the worker
  # table_name: daily_sales

on_breach: warn               # warn | fail
compatibility: backward       # backward | forward | full | none (default): schema changes akad diff accepts

schema:
  enforce_no_extra_columns: false
  columns:
    - name: sale_id
      type: string            # string | integer | long | float | boolean | date | timestamp | decimal | array | struct
      nullable: false
      allowed_values: [SALE, REFUND]
    - name: customer_email
      type: string
      classification: pii     # optional: pii | confidential | public (see Classification below)

freshness:
  max_age_hours: 25
  check_column: sale_date     # optional — uses max(column) instead of file mtime
  timezone: Asia/Kuala_Lumpur  # optional — zone of naive check_column values (default UTC)

volume:
  min_rows: 1000
  max_rows: 10000000

quality:
  - column: sale_id
    max_null_percentage: 0.0
    max_duplicate_percentage: 0.0
  - column: amount
    min_value: 0.01
    max_value: 9999999.0
  - column: discount
    max_value: 0.5
    max_violation_percentage: 0.1   # optional: up to 0.1% of rows may exceed max_value
    on_fail: warn                   # optional: report as WARN, not a breach

business_rules:
  - name: ship_date_required_when_completed
    expression: "status != 'COMPLETED' or ship_date.notnull()"
    description: "Completed orders must have a ship date"   # optional
  - name: end_after_start
    expression: "end_date >= start_date"
    key: [order_id]                    # optional: list the violating rows by order_id
```

Notes on the `schema` checks:

- `timezone_aware: true` (or `false`) on a `timestamp` column accepts pandas `datetime64[ns, tz]` columns and Arrow-backed ones (`timestamp[us, tz=UTC][pyarrow]`) alike. An Arrow `date32` column is a `date`, not a `timestamp`.
- A column name that appears more than once in the dataset fails `schema.duplicate_columns` (one clause per name), even in a contract without a `schema` section. Every other check reads the first column of that name, so the duplicate does not hide other breaches.

### Classification

`classification` (optional, since 3.4.0) says how sensitive a column's values are: `pii` (personal data), `confidential`, or `public`. Unset, the column is unclassified. It checks nothing in the data; it tells Akad and consumers how the values must be handled:

- Redaction mode `classified` (`--redact-mode classified`, `redact_values="classified"`, `AKAD_REDACT_VALUES=classified`) masks values of `pii` and `confidential` columns only, and keeps other values for diagnosis. See [Redaction](./sdk-reference.mdx#redaction).
- `akad infer --classify email=pii` writes the classification and leaves out the column's sample values. Akad never classifies a column by itself.
- `akad diff` reports a lower classification (`pii` to `public`) or a removed one as breaking, a higher or added one as non-breaking.

Classification is by column name, ignoring case: a rule over another dataset of the contract that has a column of the same name is treated as using the classified column.

By default, a failing business rule reports only the number of violating rows. Add `key` (one or more row-identifying columns) to include the offending rows under `violating_keys`:

```json
{"clause_type": "business_rule", "clause_target": "end_after_start", "status": "FAIL",
 "observed": {"violating_rows": 2}, "violating_keys": [{"order_id": "O-1042"}, {"order_id": "O-1077"}]}
```

Expressions are checked when the contract loads (`akad check` fails on `amount >>> 0`). They may use column names, `col('any name')`, `and`/`or`/`not`, comparisons, `in` a literal list, `+ - * / // %`, and the functions `isnull`, `notnull`, `abs` and `coalesce` (also the methods `.isnull()` and `.notnull()`). Division by zero gives `NULL`. A row whose expression evaluates to `NULL` is a violation, for every column dtype, as in `row_rules`: write `isnull(x) or ...` when a missing value is acceptable. On an empty dataset each business rule reports `SKIPPED`. Rule names must be unique across `business_rules` and the other rule sections.

Returned keys are deduplicated, sorted, and capped at 20 per rule (configure via `max_keys=` on `DataContractValidator`, or pass `0` for all). Redaction masks these values just like any other violating key. If a specified key column is missing from the dataset, the rule reports `ERROR`. Without `key`, the rule reports only the violation count.

## `compatibility`: which schema changes a new version may make

`compatibility` declares how the `schema` section may change from one contract version to the next, as a schema registry's compatibility level does. `akad diff` enforces it: every schema change that breaks the **old** contract's policy is reported as breaking (`violates compatibility: ...`) and the command exits `1`. It does not change what `akad validate` checks.

| Value | Promise | Upgrade first |
|---|---|---|
| `none` (default) | No schema promise beyond the usual `akad diff` classification | — |
| `backward` | The new contract accepts all data written under the old one | consumers |
| `forward` | The old contract accepts all data written under the new one | producer |
| `full` | Both | either |

"Accepts" means the data passes the `schema` checks of `akad validate`. Data written under contract W always passes the schema checks of contract R only if:

- every column R declares is declared in W (Akad requires every declared column to be present, and has no default values, so a column W does not declare may be missing);
- W's type accepts no value R's type refuses: `integer` and `long` are the same check; `date` accepts dates and timestamps; `timestamp` without `timezone_aware` accepts zoned and naive timestamps, `timezone_aware: true` / `false` only one kind; any other change of type is incompatible;
- every column R declares `nullable: false` is `nullable: false` in W;
- every column R limits with `allowed_values` is limited in W to a subset of those values;
- if R sets `enforce_no_extra_columns: true`, so does W, and W declares no column R lacks.

`backward` checks this with R = new and W = old, `forward` with R = old and W = new, `full` both ways. What each common change does:

| Change in the new version | `backward` | `forward` |
|---|---|---|
| Add a column | breaks (old data may lack it) | allowed, unless the old contract sets `enforce_no_extra_columns` |
| Remove a column | allowed, unless the new contract sets `enforce_no_extra_columns` | breaks (old consumers require it) |
| `integer` to `long`, or back | allowed | allowed |
| `timestamp` to `date` | allowed | breaks |
| `date` to `timestamp`, or set `timezone_aware` | breaks | allowed |
| Flip `timezone_aware`, or any other type change | breaks | breaks |
| `nullable: true` to `false` | breaks | allowed |
| `nullable: false` to `true` | allowed | breaks |
| Remove values from `allowed_values`, or add the list | breaks | allowed |
| Add values to `allowed_values`, or remove the list | allowed | breaks |
| `enforce_no_extra_columns: false` to `true` | breaks | allowed |
| `enforce_no_extra_columns: true` to `false` | allowed | breaks |
| A `description` | allowed | allowed |

Under `full` only changes allowed in both columns pass. Because Akad has no default values, an added column is always a violation under `backward` and `full` (in a schema registry, a field added without a default is too). Release it as a breaking change, or choose `forward` when producers upgrade before consumers.

The policy covers the `schema` section only. Changes to `quality`, `freshness`, rules and the other sections keep their usual `akad diff` classification. The old contract's value governs a diff, so a change to `compatibility` takes effect from the next version; loosening it (`full` to `backward`, anything to `none`) is itself breaking.

## `dataset`: where the data is

| Key | Formats | Meaning |
|---|---|---|
| `format` | all | `parquet`, `sql`, `iceberg`, or a format registered with `akad.register_reader()` |
| `location` | parquet | Local path or URI (`s3://`, `gs://`, `hdfs://`, ...) of a Parquet file, or of a directory of Parquet files (read recursively, hive partitions included) |
| `connection_string` | sql | SQLAlchemy URL. `${NAME}` placeholders are replaced from environment variables the operator allows |
| `table_name` | sql, iceberg | Table to read; `schema.table` for SQL, `namespace.table` for Iceberg |
| `partition_column` | sql | Column whose maximum gives the dataset's freshness |
| `where` | sql | Row filter: only the rows it selects are read. Written in the rule expression language, never as SQL (see [SQL `where`](#sql-where)) |
| `catalog_name` | iceberg | Catalog defined by the operator in `.pyiceberg.yaml` or `PYICEBERG_CATALOG__*` (default `default`) |
| `catalog_properties` | iceberg | Extra properties for `pyiceberg.catalog.load_catalog()`. Connection and credential keys need the operator's permission |

### How Parquet data is read

Akad reads Parquet through `pyarrow.dataset`, so `location` can be one file, a directory of files, or a hive-partitioned directory such as `sales/period=2024-06/part-0.parquet`. Each partition key (`period` here) becomes a column: declare it in `schema`, check it in `quality`, or use it as the `periods` column. Its type comes from the values: `year=2024` gives an integer column, `period=2024-06` a string column. When Akad reads only the columns a contract needs, partition columns count like any other column.

Akad reads only what the contract uses:

- **Columns.** The primary dataset is read with the columns of `schema`, `freshness`, `periods`, `quality` and `business_rules`, plus every column the SQL rules on it can name (in expressions, keys, `group_by`, `by`, `on`, measures, `state` and `override_column`). A further dataset is read with the columns its rules can name. The period column and the dataset's `periods.keys` are always read. `enforce_no_extra_columns` and extra validators read every column of the primary dataset.
- **Datasets.** An entry of `datasets` that no rule uses is not read at all, so an error in it (a missing file, say) is not reported.
- **Periods.** With `--periods`, the primary dataset is filtered on its period column while it is scanned, so row groups and hive partitions outside the periods are skipped. The filter keeps the periods checked, the period before them when the contract has SQL rules (temporal and transition rules look back one period), and every row whose period is missing or cannot be read. Further datasets are not filtered: their rules may read their whole history. The filter is written on the stored type: a range for dates and timestamps (widened by a day for a timestamp with a time zone, since the period is read from the local time), the list of matching values for text and integer columns (`'2024-06'`, `202406`). A column of another type (floats, for example) is read whole and the periods selected in memory. Either way the result is the same as reading everything; volume checks that count beyond the periods (`scope: full`, the trend limits) still count every row, from the period column alone.

The SQL rules run on DuckDB over the Arrow data read from Parquet, registered from Python without a copy; only the columns of the row-level checks are converted to pandas. A `NaN` in a floating-point column is `NULL` in the SQL rules, as it is for pandas input.

Integer and boolean columns arrive as pandas nullable dtypes (`Int64`, `boolean`), whether or not they hold nulls. A null therefore never turns an integer column into floats, so IDs above 2^53 stay distinct and `min_value`/`max_value` compare them exactly. Other types convert as `pyarrow.Table.to_pandas()` converts them. Arrow tables and record batches passed to `validate_dataframe()` convert the same way, and so do the Iceberg reader and the SQL reader (which reads with pandas' `numpy_nullable` backend and keeps it only for integer and boolean columns; floats, strings and timestamps get pandas' default dtypes).

### SQL `where`

`where` narrows the rows a `format: sql` dataset reads. It is written in the rule expression language and compiled to a parameterised query on the reflected table: column names must be columns of the table, and every literal is sent as a bound parameter, so no text from the contract becomes SQL.

```yaml
dataset:
  format: sql
  connection_string: ${WAREHOUSE_DSN}
  table_name: shop.stock_monthly
  where: "period >= '2024-01' and status in ('LISTED', 'CLEARANCE') and notnull(stock_value)"
```

Allowed: column names (`col('any name')` for other names), numbers, strings, `True` and `False`, `and`/`or`/`not`, comparisons, `in` / `not in` a list of literals, `+ - * /`, and the functions `isnull`, `notnull` and `coalesce`. The date and period functions of the rule language are not available, because their SQL differs between databases. As in a rule's `where`, a filter that is `NULL` for a row does not select it: write `isnull(amount) or amount > 0` to keep rows with no amount. The grammar is checked when the contract loads; an unknown column is an error when the table is read. `where` on another format is an error, and changing it is a breaking change in `akad diff`.

The operator's security policy limits what these keys can reach: which environment variables a connection string can use, which locations a contract can read, and which URI, connection and catalog options it can set. See [Security model](./security.mdx).

## `freshness`: how recent the data must be

| Key | Default | Meaning |
|---|---|---|
| `max_age_hours` | required | Largest allowed age of the newest timestamp, in hours |
| `check_column` | none | Column whose newest value is the last update time. Without it, Akad uses the file or object last-modified time |
| `timezone` | UTC | IANA zone (for example `Asia/Kuala_Lumpur`) of naive `check_column` values |
| `max_future_skew_minutes` | `5.0` | Values further in the future than this are ignored, so one future-dated row cannot hide stale data |
| `unit` | none | Epoch unit of a numeric `check_column`: `s`, `ms`, `us` or `ns`. Requires `check_column` |

How `check_column` values are read:

- **Text** is parsed row by row when formats differ (`2024-06-01`, `2024-06-01 10:00:00`, `2024-06-01T10:00:00+08:00` in one column all count). Values that are not timestamps are skipped; if none parse, the clause is `ERROR`.
- **Time-zone-aware values** (a datetime column with a zone, or text with an offset) are converted to UTC. `timezone` does not change them.
- **Naive values** are local times in `timezone`, or UTC when `timezone` is not set. A column may mix naive and aware values.
- **Daylight saving time**: a local time that occurs twice (the hour repeated when DST ends) is read as the earlier, daylight-time instant. This makes the value look older, so the check fails closed rather than open. A local time that does not exist (the hour skipped when DST starts) moves forward to the first valid time after the gap, so `02:30` on a 02:00 to 03:00 jump becomes `03:00`. No value is dropped.
- **Numbers** are read as epoch timestamps in `unit`, always in UTC. Without `unit`, a numeric column (or a text column holding numbers) is `ERROR` with a message asking you to set `unit`; Akad never reads it as a date in 1970.

```yaml
freshness:
  max_age_hours: 6
  check_column: loaded_at_epoch
  unit: s                     # loaded_at_epoch holds Unix seconds
```

## `volume`: how many rows

| Key | Default | Meaning |
|---|---|---|
| `min_rows` / `max_rows` | none | Smallest and largest allowed row count |
| `scope` | `full` | What `min_rows` / `max_rows` count when `--periods` is given: `full` counts the whole dataset, `filtered` only the rows of the periods checked |
| `max_drop_percentage` | none | Largest allowed fall in row count from the previous period to the period checked, in percent |
| `max_spike_percentage` | none | Largest allowed rise in row count, in percent |

The trend limits need a `periods` section. Akad reads the period column with `periods.grain`, so `'2024-9'` and `'2024-09'` are the same month and come before `'2024-10'`. It compares one period with the immediately previous calendar period of that grain:

- The period checked is the last period of `--periods` (`2024-06` for `--periods 2024-01..2024-06`), or the latest period in the data when no periods are given. Periods after it in the data are ignored.
- Both counts come from the whole dataset, with either `scope`, so a one-period batch is still compared with the period before it.
- A gap is never bridged. If the previous period has no rows but earlier periods do (April and June present, May missing), the data has lost a whole period: `max_drop_percentage` sees a 100% drop and `max_spike_percentage` an unbounded rise from 0 rows, and both `FAIL` unless the limit allows it.
- If there are no rows at all before the period checked, there is nothing to compare with and both clauses are `SKIPPED` with the reason (`fail_on_skipped=True` in the SDK turns that into a breach).
- A trend limit always gives a clause: `SKIPPED` without a `periods` section, `ERROR` when the period column is missing or holds values that cannot be read as the grain.

```yaml
periods:
  column: period
  grain: month
volume:
  max_drop_percentage: 10     # June may have at most 10% fewer rows than May
```

## `quality`: nulls, duplicates, bounds and value checks

Each entry names a `column` and any of `max_null_percentage`, `max_duplicate_percentage` (repeats of non-null values, as a share of all rows), `min_value` and `max_value`, and (since 3.4.0) the row-level checks below. `quality` is the one place for checks on the values of a column; `schema` declares the columns, their types, nullability and `allowed_values`.

| Key | Each non-null value must | Applies to |
|---|---|---|
| `pattern` | Match the regular expression as a whole (a full match: `[A-Z]{3}` does not accept `ABCD`) | Text columns |
| `min_length`, `max_length` | Have at least / at most this many characters (Unicode code points, not bytes: `héllo` has 5) | Text columns |
| `unique: true` | Not repeat another non-null value. NULLs are not compared, so this is `max_duplicate_percentage: 0` with its own clause and the repeated values listed | Any column |
| `precision`, `scale` | Fit `DECIMAL(precision, scale)`: at most `scale` digits after the decimal point and fewer than `precision - scale` digits before it. `scale` alone limits the digits after the point only; `precision` needs `scale` (write `scale: 0` for whole numbers) | Decimal, integer and float columns |

```yaml
quality:
  - column: account_no
    pattern: '[A-Z]{2}-[0-9]{6}'   # single quotes in YAML keep backslashes as written
    max_length: 9
    unique: true
  - column: amount
    precision: 12
    scale: 2
```

NULL values never violate these checks: `max_null_percentage` and `nullable` govern them. A failed check reports the number of violating rows and up to 10 distinct violating values (masked by redaction, see [Result format](./result-format.mdx)). A check that does not apply to the column's dtype (a `pattern` on numbers) reports `ERROR`; a column whose values are all null reports `SKIPPED`, except `unique`, which passes. Decimal values are checked exactly; a float has the digits of the shortest decimal that reads back as it (`0.1` has one digit after the point). The checks are vectorised (PyArrow and NumPy), with no per-row Python code.

**Regular expressions.** `pattern` and the rule function `matches()` use RE2 syntax everywhere: PyArrow (business rules, `quality`) and DuckDB (`row_rules` and the other SQL sections) both run RE2, so a pattern means the same in each, and RE2's linear-time matching rules out catastrophic backtracking. RE2 has no look-around (`(?=...)`) and no backreferences (`\1`). The defaults are case-sensitive and `.` does not match a newline; inline flags change them (`(?i)abc`). `\d`, `\w` and `\s` are ASCII classes in RE2; use `\pL` for any letter. A pattern is compiled when the contract loads: one RE2 cannot compile, one longer than 1,000 characters, or one with a NUL character is refused with a contract load error naming the key.

Percentage limits, here and in `volume`, are compared exactly, with the limit read as written: 7 nulls in 100 rows pass `max_null_percentage: 7`, and a drop from 100 to 93 rows passes `max_drop_percentage: 7`. The reported percentage is rounded for display only.

An entry may also set `on_fail` and a violation limit for its `min_value`, `max_value`, `pattern`, `min_length`, `max_length` and `precision` / `scale` checks (see the next section). Both apply to every check of the entry; give a column two entries to set two levels.

## `distribution`: statistics of a column

New in 3.4.0. Each entry names a `column` and bounds on any of these statistics. A bound is `{min: ..., max: ...}` (one or both, inclusive):

| Key | Statistic | Column types |
|---|---|---|
| `mean` | Arithmetic mean | Numeric (integer, float, decimal) |
| `stddev` | Sample standard deviation (n - 1 in the denominator, as DuckDB's `stddev_samp` and pandas' `std()`) | Numeric |
| `quantiles` | One bound per quantile key, `p0` to `p100` (`p50`, `p95`, `p99.9`) | Numeric |
| `sum` | Sum. Exact for integer columns (no 64-bit overflow) | Numeric |
| `distinct_count` | Number of distinct non-null values | Any hashable values |
| `distinct_ratio` | Distinct non-null values divided by non-null values (0 to 1), compared exactly | Any hashable values |
| `psi` | Population stability index against a reference distribution (below) | Numeric bins, or categories of any type |

```yaml
distribution:
  - column: order_amount
    mean: {min: 40, max: 160}
    stddev: {max: 90}
    quantiles:
      p50: {min: 25, max: 120}
      p95: {max: 600}
    sum: {min: 0}
    psi:
      max_psi: 0.25
      edges: [-.inf, 20, 80, 200, .inf]
      proportions: [0.20, 0.45, 0.25, 0.10]
  - column: quality_grade
    distinct_count: {min: 3, max: 10}
    on_fail: warn                    # optional: every check of the entry reports WARN, not FAIL
    psi:
      max_psi: 0.1
      reference: refs/quality_grade.json   # {"categories": ["A", "B", "C"], "proportions": [0.5, 0.3, 0.2]}
```

How the statistics are computed:

- **NULLs are ignored**, as in SQL aggregates; so is NaN, which pandas reads as a missing value. `observed` reports the non-null count next to the row count.
- **A column with no non-null value has no statistic**: every check of the entry fails (it does not pass or skip), with `"value": null`. This includes an empty batch. A sample standard deviation also needs two non-null values.
- **Quantiles** use linear interpolation between the two nearest values (type 7: numpy's default `linear`, pandas' `Series.quantile`, DuckDB's `quantile_cont`). The p50 of `[1, 2, 3, 4]` is 2.5.
- The checks see the batch the row-level checks see: with `--periods`, only the rows of those periods.
- They are computed with PyArrow compute, without DuckDB. Numeric columns are not copied; a contract without a `distribution` section does no extra work.
- A statistic of a column that is not numeric (text, boolean, dates), or a distinct count of values that cannot be hashed, is `ERROR`. A missing column fails the `distribution` clause.

The result has one clause per statistic (`distribution.mean`, `distribution.quantile` per key, `distribution.psi` ...). `observed` always holds `metric` (`mean`, `stddev`, `p95`, `sum`, `distinct_count`, `distinct_ratio`, `psi`) and `value`, so later runs can read the values back by name. See [Result format](./result-format.mdx). These checks describe the column as a whole: `split()` and the failed-row export list them as "not a row-level check".

### PSI

PSI compares the share of values in each bin with the reference share: PSI = sum over bins of (actual - expected) x ln(actual / expected). Common thresholds are 0.1 (no significant shift) and 0.25 (a significant shift). The check passes while PSI is at most `max_psi`.

- **Numeric bins**: `edges`, strictly increasing (`.inf` and `-.inf` allowed). Bin i holds `edges[i] <= v < edges[i+1]`; the last bin also holds its right edge.
- **Categories**: `categories`, a list of values matched exactly (`"1"` is not `1`).
- `proportions`: the expected share of each bin, between 0 and 1. They must sum to 1 within 0.001.
- Values outside every bin (beyond the edges, or not in `categories`) form one extra bin whose expected share is 0. `observed.outside` counts them.
- A share of 0 (an empty bin, on either side) counts as 0.0001, so the logarithm stays finite.
- NULLs are left out; the shares are of the non-null values.

The bins can be inline or in a JSON or YAML file named by `reference`, holding `edges` (or `categories`) and `proportions`. A relative path is relative to the contract file. The file is read when the contract loads (`akad.load_contract`, `DataContractValidator(contract_path=...)`, every CLI command), so a missing or invalid file is a load error. The file must lie inside the locations the security policy allows (`AKAD_ALLOWED_LOCATIONS`, see [Security](./security.mdx)); URIs are refused. The loaded bins are kept in the contract model next to `reference`, so `akad diff` sees a change to the file's content. A contract built from a Python dict must give the bins inline.

Bins are checked when the contract loads: edges must increase, there must be one proportion per bin, and the proportions must sum to 1.

### Redaction

Under redaction a distribution check is masked like a quality bound: the `value` of a passed check becomes `"[REDACTED]"` (a quantile, or a mean or sum over few rows, can be a cell value), and a failed check's whole `observed`. `metric`, `non_null`, `total` and `outside` stay. Under redaction mode `classified`, only checks on a `pii` or `confidential` column are masked.

### `akad diff`

Narrowing a bound or adding a check or a quantile is non-breaking. Widening a bound, removing a bound, check or quantile, raising `max_psi`, and any change to a PSI reference (edges, categories, proportions, or the `reference` path) are breaking.

## `on_fail` and violation limits

Every check is all-or-nothing by default: one violating row fails it, and a failed check makes the run a breach. Two optional settings relax that per check. Both are new in 3.4.0; a contract that does not use them behaves as before.

### `on_fail: warn`

`on_fail` is `fail` (the default) or `warn`. A failed check with `on_fail: warn` reports the status `WARN` instead of `FAIL`:

- a run whose only failures are `WARN` clauses is `COMPLIANT`; one `FAIL` still makes it a `BREACH`;
- `on_breach: fail` never raises for a `WARN`, and `on_breach_callback` is not called; the SDK logs one warning naming the clauses;
- `akad validate` exits `0` and lists the clauses under `Warnings`; `-o json` gives them `"status": "WARN"` and counts them in `clause_counts`;
- redaction masks a `WARN` clause like a `FAIL` clause;
- a check that cannot run is still `ERROR`, and a skipped one `SKIPPED`: `on_fail` changes only what a failure means.

| Where | Applies to |
|---|---|
| `schema.on_fail` | `schema.no_extra_columns`, `schema.duplicate_columns`, and every column that sets no `on_fail` of its own |
| `schema.columns[].on_fail` | The column's checks: `schema.column_exists`, `schema.column_type`, `schema.column_nullable`, `schema.allowed_values` |
| `freshness.on_fail` | `freshness` |
| `volume.on_fail` | Every `volume.*` clause |
| `quality[].on_fail` | Every clause of the entry |
| `distribution[].on_fail` | Every clause of the entry |
| `on_fail` on a rule | The rule, in `business_rules` and in every SQL rule section |

```yaml
schema:
  on_fail: warn               # schema-wide checks and columns without their own on_fail
  columns:
    - name: sale_id
      type: string
      on_fail: fail           # a missing or mistyped sale_id is still a breach
    - name: channel
      type: string
      allowed_values: [web, store]   # a new channel is a warning
volume:
  max_drop_percentage: 20
  on_fail: warn
```

`on_fail` is not the rule field `severity`. `severity: soft` lets rows be exempted through `override_column`; it does not change how a failure is reported. The two can be combined.

### Violation limits: `max_violations` and `max_violation_percentage`

A check that counts rows can tolerate some violating rows. Set one of:

- `max_violations`: the most violating rows that still pass (an integer, 0 or more);
- `max_violation_percentage`: the largest share of rows that may violate, in percent (0 to 100). It is compared exactly, like the other percentage limits: 7 violating rows in 100 pass `7`.

Setting both on one check is an error. Without a limit, no violating row is allowed.

| Where | Violating rows | Out of |
|---|---|---|
| A `schema` column with `allowed_values` | Non-null values outside the list | All rows |
| A `quality` entry with `min_value` or `max_value` | Non-null values beyond the bound (each bound is its own clause) | All rows |
| A `quality` entry with `pattern`, `min_length`, `max_length` or `scale` | Non-null values that fail the check (each check is its own clause; `unique` takes no limit, use `max_duplicate_percentage`) | All rows |
| A `business_rules` entry | Rows whose expression is false or NULL | All rows checked (the batch with `--periods`) |
| A `row_rules` entry | Rows that break `expect` (rows, not distinct keys) | The rows `where` selects in the batch |

Rows exempted by `override_column` or outside `effective_from` / `effective_to` count as checked rows that pass. A limit on a check that counts nothing (`max_violations` on a column without `allowed_values`, or on a `quality` entry with none of the checks above) is refused when the contract loads. Aggregate, reconciliation, temporal and transition rules count groups, entities or months, not rows, and do not accept the limits.

```yaml
schema:
  columns:
    - name: currency_code
      type: string
      allowed_values: [MYR, USD, SGD]
      max_violations: 10            # up to 10 rows may hold another code
business_rules:
  - name: positive_amount
    expression: "amount > 0"
    max_violation_percentage: 0.5   # at most 0.5% of rows may break the rule
```

A check within its limit is `PASS`, even with some violating rows; a check beyond it is `FAIL` (or `WARN` with `on_fail: warn`). Its result adds the limit to `expected` (`{"max_violations": 10}`) and the counts to `observed` (`{"violating_rows": 3, "total_rows": 1200, "percentage": 0.25}`), and `violating_keys` still lists the violating rows of a rule with a key. See [Result format](./result-format.mdx).

## `custom_checks`: checks written in Python

Each entry names a registered check type and gives its parameters; the contract holds no code. Akad validates the parameters against the check's own model when the contract loads.

```yaml
custom_checks:
  - type: barcode_valid     # registered with akad.register_check() or an 'akad.checks' entry point
    name: product_barcode   # optional: clause target and identity in akad diff (default: the type)
    on_fail: warn           # optional: fail (default) or warn
    column: barcode         # parameters, defined by the check
```

An unknown type is a load error that lists the registered types; a bad parameter is a load error with the problem. A check that raises, or returns a malformed result, gives an `ERROR` clause of type `custom.<type>` and the run goes on. See [Custom checks](./custom-checks.mdx) for writing and packaging a check.

## Rules across rows, tables and months

These sections are optional; contracts that omit them continue to work unchanged. For full syntax, worked examples, and limits, see [Rules across rows, tables and months](./rule-types.mdx).

| Key | Purpose |
|---|---|
| `datasets` | Auxiliary datasets referenced by alias (`totals`, `orders`, ...) for cross-table rules. The primary `dataset` is always aliased as `snapshot`. |
| `periods` | Reporting-period column, its `grain` (`day`, `week`, `month` (default), `quarter`, `year`) and per-dataset entity keys, required by temporal and transition rules. |
| `row_rules` | SQL-backed row-level assertions (`where` + `expect`) with consistent NULL handling and rounding. |
| `aggregate_rules` | Totals, counts, min/max assertions, and key uniqueness checks over grouped rows. |
| `reconciliation_rules` | Cross-dataset comparisons and lookups: `equal`, `compare`, `exists`, `not_exists`, `lookup`. |
| `temporal_rules` | Multi-month checks for a single entity: `continuity`, `compare_previous`, `max_run`. |
| `transition_rules` | Allowed and forbidden state-column transitions between consecutive months. |

Entries in `business_rules` also accept `source` (the regulatory or policy clause enforced), `severity` (`hard` or `soft`), `override_column` (soft rules only; booleans, `1`/`0`, or the text `true`/`false`, `yes`/`no`, `y`/`n`, `1`/`0` in any case), `effective_from`, `effective_to`, `tolerance` (rounding and slack for the numeric comparisons of the expression, as in `row_rules`), `on_fail` and a violation limit (see [`on_fail` and violation limits](#on_fail-and-violation-limits)). Rules in the five SQL-backed sections above accept the same fields; of them, only `row_rules` accept a violation limit.

```yaml
reconciliation_rules:
  - name: units_match_totals
    kind: equal
    left:  {dataset: snapshot, measure: {sum: stock_qty}}
    right: {dataset: totals, where: "account == 'UNITS_IN_STOCK'", measure: {sum: amount}}
    by: [period]
```

These sections require DuckDB: install it with `pip install "akad-framework[rules]"`.