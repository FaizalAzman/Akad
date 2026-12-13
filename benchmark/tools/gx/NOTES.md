# Great Expectations (GX Core 1.25.0) notes

## Backend (spike outcome)

- Ephemeral context (`gx.get_context(mode="ephemeral")`), one new context and one new
  temporary SQLite file per batch (under the system temp dir, deleted afterwards).
- **DuckDB through duckdb-engine does not work with GX 1.25.** `context.data_sources.add_sql(
  connection_string="duckdb:///...")` connects, but every query GX runs returns no rows:
  `SqlAlchemyExecutionEngine.execute_query` closes the SQLAlchemy connection before the caller
  fetches the result (dialects outside its persistent-connection list, which holds only SQLite,
  SQL Server, BigQuery and Databricks), and a DuckDB cursor is dead once its connection is
  closed. The first metric (`table.row_count`) fails with `IndexError: list index out of range`.
  `pool_reset_on_return=None` and `create_temp_table=False` did not help. The only fix would be
  patching GX internals, which was not done. Fallback as agreed: SQLite.
- Pandas data source: **not used.** All 35 rules run on the SQL (SQLite) data source, one
  table asset per table with a whole-table batch definition. Built-in Expectations with
  `row_condition` work on the SQL source, so one arrangement serves all rules.
- Loading (set-up code in `common.py`): `batchio.read` frames written with `DataFrame.to_sql`;
  DATE and month columns become ISO text `YYYY-MM-DD` (so text comparison is date comparison),
  bool columns become 0/1 integers (NULL kept), five indexes on the join keys.
- All Expectations of a table are validated as one suite (`batch.validate(suite)`); each
  Expectation carries `meta={"rule": id}` so results map back to rules. If a suite call raises,
  the rules of that table are re-run one by one so a broken rule gives ERROR only for itself.
  A per-Expectation exception is also reported as ERROR for its rule.
- `n`: `unexpected_count` for column-map Expectations (result format BASIC, count not
  truncated), `observed_value` (number of returned rows) for `UnexpectedRowsExpectation`,
  summed over the Expectations of a rule. Every query returns one row per violating key.
- Progress bars are switched off through `context.variables.progress_bars`; analytics through
  the `GX_ANALYTICS_ENABLED` environment variable (set in `adapter.py`).

## Levels

E0: 16 rules (RI-01, 04-12, 14, 16-18, 20, 21). E1: 19 rules (RI-19, 25-34, 36-39, 41, 42, 44,
45). E2: none. E3: none (the 11 non-headline rules are not implemented, not classified).

## Semantics items and how GX constructs follow them

- **S4 (NULL).** GX column-map Expectations skip NULL values, and a `row_condition` that is NULL
  drops the row (which matches "A NULL is not checked"). For "A true and B NULL is a violation"
  every implication whose consequent is a column carries an extra
  `ExpectColumnValuesToNotBeNull` with the same `row_condition` (E0). The consequent column is
  `NOT NULL` in schema.yaml for most rules, but a faulty batch may still hold NULL there.
  RI-01 and the RI-21 consequent are treated the same way (NULL is not a valid domain value).
- **S4 with a soft override (RI-11, RI-12).** "Skip rows whose override is true" must still check
  rows where the override is NULL. `row_condition` cannot nest OR inside AND, so the guard is
  written as an OR of two AND conditions (`dpd > 30 and override = false` or
  `dpd > 30 and override is null`). Still a scalar filter, E0.
- **S7 (rounding).** RI-18 asserts `compensation_capitalised = 0` after rounding to 2 dp; this is
  `ExpectColumnValuesToBeBetween(-0.005 < x < 0.005)` (both bounds strict). In the E1 rules the
  comparison uses `round(x, 2)` on both sides. The 1% terms of RI-27 and RI-29 are computed in
  integer cents (half away from zero) rather than as `0.01 * x` to avoid binary-float errors at
  exact halves.
- **S8 (previous month).** Always a keyed self join on `date(period, '-1 month')`, never row
  order. A missing previous row removes the row from the join, so the rule is not checked.
- **S9 / S10 (runs).** `RUN(c) at t >= k` is "the number of distinct months in [t-k+1, t] with
  c true equals k", counted in the batch (a missing month or NULL breaks it). The first
  evaluable month comes from `min(period)` of the snapshot. RI-45 reports every row at which
  the 7 months t-6..t are all flagged, which is every month beyond the sixth of a run.
- **S6 (one-sided keys).** Periods (or period, stage) are taken as the union of both sides and
  a missing side counts as 0. For RI-30 the key set includes any stage value found in the
  snapshot (also an invalid one such as 4), as S6 says "every key present on either side".
- **S15 (effective date).** RI-44 uses `last day of t >= '2024-12-05'` written as a literal.

## Readings and ambiguities

- Batch periods (RI-38, RI-42, RI-44): "t in the batch" is read as `t <= max(snapshot.period)`
  and the first month as `min(snapshot.period)`.
- RI-36 / RI-37: "oldest instalment" is the minimum `due_date` among instalments due by the
  last day of t and unpaid at that day (S14). dpd is compared as `coalesce(dpd, -1) <> expected`,
  so a NULL dpd is a violation. RI-37 counts moratorium days from `max(d0 + 1, moratorium_start)`
  to `min(last day of t, moratorium_end)` inclusive; a NULL `moratorium_end` removes no days.
- RI-19: month-end clamping in SQLite is written as the smaller of
  `start of month + 6 months + (day - 1) days` and `last day of the target month`.
- RI-21: a NULL `counterparty_class` is treated as "not in the list", so `floor_excluded` must
  be false there.
- Join queries are the only place where the `{batch}` placeholder must be given an alias by the
  rule (GX adds `AS subselect` only when the query has no JOIN keyword).
