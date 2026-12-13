# dbt notes

Versions: dbt-core 1.12.8, dbt-duckdb 1.11.1, dbt_utils 1.3.0 (installed with `dbt deps` inside
`project/`; the package is in `project/dbt_packages`).

Setup: six pass-through views over the batch Parquet files (`var("batch_dir")`); the rules are tests
named `RI_xx`. The adapter parses the project once per process and reuses the manifest for every
batch (`dbtRunner(manifest=...)`), then runs one `dbt build` per batch (in-memory DuckDB, own
temporary target path). `runtime_s` is the build of that batch only; the one-off parse (about 4 s per
adapter process) is excluded. Skipped or errored tests are reported as ERROR.

Levels: 17 rules E0 (dbt core `not_null`, `dbt_utils.expression_is_true` with `where`), 18 rules E1
(singular tests), no E2, no E3.

## Semantics items and constructs

- S4 (NULL): `expression_is_true` selects rows where `not(expr)` is true, so a NULL expression would
  pass silently. Every asserted expression is therefore wrapped to be non-NULL
  (`coalesce(..., false)` or `is true`); guards go in `where`, which drops NULL guards. Soft rules
  use `flag is not true` in the `where` (a NULL override flag does not exempt the row).
  This stays E0 because the wrapped expressions are scalar.
- S7 (rounding): `round(x, 2)` of DuckDB on both sides; all money comparisons.
- S5/S6 (empty aggregates, one-sided keys): E1 tests use conditional sums (`case when ... else 0`)
  or a full outer join of two per-key aggregates with `coalesce(v, 0)`.
- S8 (previous month): keyed self-join on `period = cast(cur.period - interval 1 month as date)`.
- S9/S10 (runs): a run of k months ending at t is judged as "k distinct months in
  [t-(k-1), t] all true" (self-join on facility and a month range, `count(distinct period)`); a
  missing month or NULL cannot count, so the run breaks. The evaluable-month condition is
  `period >= min(period) + (k-1) months`. RI-45: run of 7 ending at t is a violation of month t.
- S15 (effective date): RI-44 hard-codes `date '2024-12-05' <= last_day(period)` in the test.
- Key output: E1 tests return one row per violating key (`distinct` where duplicates could multiply
  rows). The E0 tests return one row per violating snapshot / restructuring row; if a key were
  duplicated in the data (RI-24), n would count rows.
- RI-37 uses the earliest moratorium_start and the latest moratorium_end of the facility's events
  (at most one event has a moratorium). DuckDB `greatest`/`least` ignore NULL, so a NULL
  moratorium_end with a start counts as running to the end of the month.

## Readings and ambiguities

- RI-10, RI-21: "is true exactly when" is read as `(flag is true) = (condition)`; a NULL flag counts as
  not true; a NULL `stage` / `counterparty_class` makes the asserted part NULL, hence a violation.
- RI-29: "not floor_excluded" is read as `floor_excluded = false`; a NULL flag row is not in the base.
- RI-30, RI-31, RI-32: keys are the periods (and stages) present in either table. Snapshot rows with
  NULL stage are ignored in RI-30.
- RI-26: only stages 1, 2, 3 are summed.
- RI-34: the condition of the event is part of the exists search (S12). A NULL in the event condition
  makes the event non-qualifying (3-valued logic, `not (NULL)` is not true).
- RI-36/37: an instalment with NULL `amount_paid` and a non-NULL `paid_date` on time is treated as
  paid (the comparison is NULL, not true).
- RI-38: "in the batch" for t is `t <= max(snapshot.period)`.
- Spec/examples: no error found; the gate passed on the first full run.
