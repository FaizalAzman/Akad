# Wishlist: a data engineer's and data architect's view

*Checked against Akad 3.4.0 (`ec267d0`) on 2026-12-22.*

Every item was checked first. "Today" says what Akad 3.4.0 does. Most of it was
observed by running small contracts against it; points marked *(code)* were read
from the source. Effort is relative: S is one focused change, M touches several
modules, L needs a design first.

**In short:** the rule engine already covers most of what I would ask for. The
gaps are around it: which data was read, how much of it, and what proof is left
afterwards. The three false passes in section 1 came first and are now fixed: a
gate that says COMPLIANT about data it did not fully look at matters more than
any new feature.

## 1. Fixed: Akad passed when it should not

I found three false passes in 3.4.0. All three are fixed for 3.5.0.

| # | Problem in 3.4.0 | Now | Setting |
|---|---|---|---|
| F1 | **Requested periods with no data passed.** `--periods 2025-01` on a file with no 2025 rows: `COMPLIANT`, exit 0, even with `on_breach: fail` and `on_error: fail`. A range with one month missing passed even with `--fail-on-skipped`. | A `periods.missing` clause names them. No rows in any requested period is a breach; a gap in the range is a warning. | `periods.on_missing: fail \| warn \| ignore` |
| F2 | **Schema drift inside a Parquet directory was invisible.** Only the first file's schema was used, so a renamed column read as NULL and an extra or retyped column passed, in `akad compat` too. | `validate` and `compat` compare the file footers. A `schema.file_schema` clause names the column and the files. | `dataset.on_schema_drift: fail \| warn \| ignore` |
| F3 | **An `s3://` output path was written to local disk.** `--results-dir s3://bucket/x` exited 0 and created a local folder named `s3:`. | `--results-dir`, `--report` and `--failed-rows` write to `s3://`, `gs://`, `abfs://` and `hdfs://`. Other schemes are refused before the run. | none |

Still open: fields inside a struct or array are not compared between files.

## 2. Wishlist

### Must have

**W1. Read less from SQL and Iceberg.** (M)
- *Why:* a wide warehouse table is where reading everything hurts most.
- *Today:* pruning and the period filter work for Parquet only. A contract with
  one column and `--periods 2024-01` ran `SELECT id, big1, big2, period FROM t`,
  with no `WHERE`. The Iceberg reader accepts a column list, but the engine never
  passes one *(code)*. A SQL `where` helps, but it is fixed in the contract.
- *Wish:* pass the existing read plan and period filter to both readers.

**W2. Record exactly what was checked.** (S to M)
- *Why:* an auditor asks "which data, under which contract?" The report cannot
  answer that if someone edits a contract without raising its version.
- *Today:* a result has the contract name and version, location, time and row
  count. It has no contract hash, Akad version, requested periods, Iceberg
  snapshot ID or file list.
- *Wish:* add these to the result and report. New fields fit result format 1.x.

**W3. Pin an Iceberg snapshot or branch.** (M)
- *Why:* write-audit-publish needs to check a branch before consumers see it.
- *Today:* `snapshot_id` is an unknown key. Data and freshness are read by two
  separate table loads *(code)*, so a commit between them can mix two snapshots.
- *Wish:* `snapshot_id` and `branch`, with one snapshot resolved once per run.

**W4. Let installed packages provide readers.** (S)
- *Why:* this opens up Delta, CSV and vendor formats without growing the core.
- *Today:* `register_reader()` works only inside a Python process. Custom checks
  have an entry point; readers do not. So the CLI rejects `format: delta`,
  including in `akad check` in CI.
- *Wish:* an `akad.readers` entry point like `akad.checks`, with reader options
  validated the same way.

**W5. Choose the data location at run time.** (S)
- *Why:* dev, staging and production should share one reviewed contract.
- *Today:* `validate` has no `--location`, and `${VAR}` in `location` is taken
  literally. The SDK can validate a frame you loaded yourself.
- *Wish:* `--location` and `--dataset alias=location`, under the same
  `AKAD_ALLOWED_LOCATIONS` policy, with the override shown in the result.

### Should have

**W6. Checks inside structs and arrays.** (L)
Today a column can be typed `struct` or `array`, but nothing inside it can be
declared: `addr.city` is "not found". Wish: nested `fields` and `items`, and
paths in rules. API and event data needs this.

**W7. Schema and quality checks on secondary datasets.** (M)
Today `schema` and `quality` cover only the primary dataset. Rules can read the
others, but a changed type in the ledger you reconcile to is not checked. Wish:
let `datasets.<alias>` point to that dataset's own contract.

**W8. Decimal precision in the schema.** (S)
Today `precision` and `scale` exist under `quality`, which checks values. The
schema cannot require the column itself to be `DECIMAL(18,2)`, so `akad compat`
cannot stop a producer narrowing a money column.

**W9. Validate many contracts in one command.** (M)
Today `validate` takes one contract. Passing `-c` twice silently uses the last
one, and a directory is an error. Wish: `akad validate contracts/` with one
summary and exit code, and an error on repeated `-c`.

**W10. Stronger `akad check`.** (S)
Today a rule that names a column missing from `schema.columns` loads cleanly.
Wish: warn about it (not an error, since undeclared columns can be legal).

**W11. Contract unit tests.** (M)
Rules are code, so they need examples. Today you write these in Python with
`validate_dataframe()`. Wish: `akad test`, with small good and bad rows in YAML
and the clauses expected to fail. The benchmark's worked examples could seed it.

**W12. Waivers that expire.** (M)
Today the choice is `on_fail: warn`, which stays until someone removes it, or a
row-level `override_column`. Wish: a waiver with a reason, approver and end date
that fails again after that date and appears in the evidence report.

### Nice to have

| # | Wish | Today | Effort |
|---|---|---|---|
| W13 | **Delivery deadline**: "by 09:00 on working days" | Only `max_age_hours`, so weekends need a loose limit | M |
| W14 | **Hourly periods** | Shortest `grain` is `day` | S to M |
| W15 | **Distribution checks per segment** (per branch or product) | Whole column only; drift in a small segment is hidden | M |
| W16 | **Distinct count in aggregate rules** | Only `sum`, `count`, `min` and `max`; an average can be written as sum / count | S |
| W17 | **Reuse contract fragments** (shared currency lists or audit columns) | No include or `extends` | M |
| W18 | **Generate DDL from a contract** | No command for it; `akad schema` prints the contract format's own JSON Schema | M |
| W19 | **`infer` for Iceberg** | `--format` accepts `parquet` and `sql` only | S |

## 3. The larger architectural question: run checks where the data is

Akad loads the selected data into memory. My test had 10 million rows and three
columns (128 MB of Parquet):

| | Time | Peak memory |
|---|---|---|
| `akad validate` (schema, duplicates, bounds, one row rule) | 1.8 s | 1,374 MB |
| One hand-written DuckDB query over the file, with similar checks | 0.26 s | 306 MB |

This is a rough comparison from a single run, not a benchmark: the query does less
(no type checks, no violating keys, no report). It does suggest room to run the
schema and quality checks on DuckDB for Parquet, as the SQL rules already do.
I would do that (L) before any warehouse pushdown (L), which needs one SQL dialect
per database and proof that all of them give the same verdict.

## 4. Already there, so not on the list

| I would have asked for | Akad 3.4.0 |
|---|---|
| Foreign keys and orphans | `reconciliation_rules`, `kind: exists` (tested) |
| Overlapping validity dates (SCD2) | `not_exists`, joining a dataset to itself (tested) |
| Gaps in validity dates (SCD2) | `lookup` on the next start date (tested) |
| Restated values against an earlier copy | `exists` with the old copy as a second dataset (tested) |
| Ledger-to-report totals with tolerance | `equal` and `compare` |
| State machines and month-on-month rules | `transition_rules`, `temporal_rules` |
| Distribution drift | `distribution`, PSI included |
| Quarantine of bad rows | `split()`, `--failed-rows` |
| Breaking-change gate | `akad diff`, `compatibility`, `akad compat` |
| PII-aware output | `classification` with redaction |
| Custom logic | `custom_checks` through an entry point |
| Regulatory traceability | `source` on rules, `akad trace`, evidence report |

The SCD2 and restatement patterns are easy to miss, so the rule types page now has
recipes for them.

## 5. Previously declined

These issues were closed as not planned, to keep Akad lean. I left them out above.

| Issue | My view |
|---|---|
| #65 Baselines from earlier results | **Worth reopening.** `--results-dir` already writes the history, and fixed limits go stale. It needs only files. |
| #66 ODCS import and export | **Reopen if a second team or a catalog must read the contracts.** Otherwise it can wait. |
| #68 Airflow, Dagster, OpenLineage, OpenTelemetry | **Agree with declining.** The JSON result is stable, so these can be separate packages. |

The published roadmap described version 1.3.0 and listed all three as upcoming
work. It now matches these decisions.

I would also not ask for a scheduler, dashboard, registry server or alerting.
Akad removed the last three in 3.0.0, and being only a library is a strength.

## 6. Suggested order

1. **Trust:** F1, F2, F3 (done)
2. **Evidence:** W2, then W3
3. **Reach:** W4, W5, W1
4. **Daily use:** W8, W10, W9, W11
5. **Design first:** W6, W7 and section 3
