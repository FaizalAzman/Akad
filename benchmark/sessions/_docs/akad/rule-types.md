---
title: "Rules Across Rows, Tables and Months"
description: "Row, aggregate, reconciliation, temporal and transition rules on DuckDB."
---

`quality` and `business_rules` evaluate one column or one row at a time. Five additional SQL-backed sections share a single expression language: the first expresses row-level rules in that language, while the other four span groups, tables, and time:

- `row_rules` evaluate **individual rows** within a dataset.
- `aggregate_rules` evaluate **groups of rows** within a dataset.
- `reconciliation_rules` compare values and rows **across datasets**.
- `temporal_rules` track an entity's values **across consecutive months**.
- `transition_rules` constrain how a **state column changes** from one month to the next.

Contracts without these sections behave identically to before. This guide assumes familiarity with the [contract format](./contract-reference.mdx). The examples below come from an online shop with warehouses, validated against shop rules.

## When to use which rule type

| Question | Section | Kind |
|---|---|---|
| Must a condition hold on every row, or on the rows a filter selects? | `row_rules` | `where` + `expect` |
| Is this key unique? | `aggregate_rules` | `unique` |
| Does a group of rows add up (a total, a count, a ratio)? | `aggregate_rules` | `measures` + `expect` |
| Does a total in one table equal a total in another? | `reconciliation_rules` | `equal` |
| Does a formula over totals from several tables hold? | `reconciliation_rules` | `compare` |
| Does every row have a partner row in another table? | `reconciliation_rules` | `exists` |
| Must no row have a partner row in another table? | `reconciliation_rules` | `not_exists` |
| Does a row agree with a figure computed from other tables? | `reconciliation_rules` | `lookup` |
| Does an entity that was there last month show up again? | `temporal_rules` | `continuity` |
| Does this month's value agree with last month's? | `temporal_rules` | `compare_previous` |
| Does a condition last no longer than N months? | `temporal_rules` | `max_run` |
| Is a change of a state column forbidden, or allowed only on conditions? | `transition_rules` | `forbid`, `requires`, `requires_run` |
| Which state changes are allowed at all? | `transition_rules` | `allowed_transitions` |

## Setup

### Datasets

`dataset` is the primary dataset, always referenced in rules under the alias **`snapshot`**. Use `datasets` to declare any auxiliary datasets, each using the same fields as `dataset`. Akad reads an auxiliary dataset only if some rule uses it, and from Parquet only the columns the rules can name. `snapshot` is a reserved alias.

```yaml
dataset: {format: parquet, location: data/snapshot/}      # alias "snapshot"
datasets:
  totals:        {format: parquet, location: data/totals/}    # shop-wide totals by account
  flows:         {format: parquet, location: data/flows/}
  price_changes: {format: parquet, location: data/price_changes/}
  orders:        {format: parquet, location: data/orders/}
  suppliers:     {format: parquet, location: data/suppliers/}
```

If an auxiliary dataset cannot be read, validation continues and every rule that depends on it reports `ERROR` with the failure reason.

### Periods

Multi-period rules need to know which column holds the reporting period, how long a period is, and which columns identify an entity.

```yaml
periods:
  column: period          # default: period
  grain: month            # day, week, month (default), quarter or year
  keys:
    snapshot: [product_id]
    flows:    [warehouse, line]
    totals:   [account]
```

- A dataset containing the period column is *periodic*. Datasets without it (such as `price_changes` and `orders` above, which carry event dates instead) are matched to periods via date functions like `period_of()` and `period_end()`.
- `keys` defines the entity key for each periodic dataset. Temporal rules use it unless they specify their own `key`, transition rules require it, and violation reports use it to identify failing rows.
- `grain` sets the length of one period: a calendar `day`, an ISO `week` (Monday to Sunday), a calendar `month`, a `quarter` (starting January, April, July, October) or a calendar `year`. "The previous period" in temporal and transition rules, runs in `max_run` and `requires_run`, `period_of`, `period_end` and `days_in_period`, and `effective_from` / `effective_to` all follow it. This page says "month" for the default grain.
- A period column may store `'2024-06'` strings, dates, timestamps, pandas `Period` values, or `202406` integers (also with a `NULL`, which makes pandas store them as `202406.0`). Other accepted text: `2024` (a year), `20240617` or `'2024-06-17'` (a day), `'2024-Q2'` (a quarter), `'2024-W25'` (an ISO week), and any ISO 8601 date or timestamp. Akad moves every value to the start of its period of the contract's grain, so `'2024-06-17'` is the month `2024-06` at month grain and the day itself at day grain. Violating keys show periods as `2024-06-17` (day, and the Monday of a week), `2024-06`, `2024-Q2` or `2024`.
- A period value that cannot be read (`'2024-13'`, `'last month'`, `202406.5`) is never guessed. The run reports an `ERROR` clause of type `periods` that names the column and one such value, and the temporal and transition rules on that dataset report `ERROR`. Row-level checks still check the row.

**Selecting periods to validate.** Pass `--periods` at run time:

```bash
akad validate -c contracts/shop.yaml --periods 2023-12..2024-12   # a range
akad validate -c contracts/shop.yaml --periods 2024-06            # one month
```

A bound may be written in any of the forms above. A bound coarser than the grain covers all of its periods: with `grain: day`, `--periods 2024-06` checks 2024-06-01 to 2024-06-30, and `--periods 2024-06-02` checks that one day.

Each periodic dataset has its own *batch*: the periods given with `--periods`, or, when `--periods` is omitted, every period from that dataset's own earliest to its own latest period. A totals table that already holds March therefore does not make `continuity` on `snapshot` look for March rows. What each rule sees:

| Rule, side | Rows |
|---|---|
| `row_rules`; the left side of `exists`, `not_exists` and `lookup` | the batch, and the rows without a period |
| `aggregate_rules`; `equal` and `compare` reconciliations | the batch, and the rows without a period (a `NULL` period is a group of its own) |
| `temporal_rules`, `transition_rules` | the batch as the current period, joined to the period before it, which may lie just before the batch; rows without a period are skipped |
| the right side of `exists`, `not_exists` and `lookup`; `when_exists` | every row of the dataset, history included |

The right sides read the whole dataset so that an "on record" rule still finds a record from before the batch: a supplier contract from 2023 satisfies an `exists` rule for a product checked in `--periods 2024-06`. A lookup that should only read the same month must say so, with `on: [product_id, period]` or a `match_where` on the period.

The primary dataset (`snapshot`) is kept only for the batch, the period before it and its rows without a period; the other datasets are kept whole. Datasets without a period column are never filtered by period. From Parquet, the primary dataset is filtered this way while it is read, so the other periods are never loaded (see [How Parquet data is read](./contract-reference.mdx#how-parquet-data-is-read)).

**Rows without a period.** A row whose period is `NULL` (or empty text) is never dropped silently. The schema, quality and business rule checks, `row_rules` and the left side of `exists` / `lookup` check it as usual, with or without `--periods`, and `nullable: false` on the period column reports it. Temporal and transition rules cannot place it in time; they skip it and their result says so, for example `1 row(s) of 'snapshot' have no month (missing or unreadable) and were not checked by this rule`.

A month present in only one dataset is still evaluated by a rule that compares datasets. If `snapshot` contains February data but `totals` does not, a reconciliation rule comparing the two by `period` sees a total of `0` for February.

In Python, pass `DataContractValidator(contract_path=..., periods="2023-12..2024-12")` or a `(first, last)` tuple.

### Install

```bash
pip install "akad-framework[rules]"
```

The five rule types execute as SQL on DuckDB in-process alongside your pipeline—no external server is required. If DuckDB is not installed, rules in these five sections report `ERROR` with this install hint, while `quality`, `business_rules`, and other core checks continue to run.

### The DuckDB session

Each run opens its own in-memory DuckDB connection, locked down so that a compiled rule can only read the datasets of the run. Akad hands the datasets to DuckDB from Python (Arrow tables, scanned in place, or pandas DataFrames); DuckDB never opens a file itself:

- no file, network or extension access (`enable_external_access`, `autoinstall_known_extensions` and `autoload_known_extensions` are off);
- the session time zone is UTC, so `period_of`, `period_end`, `days_in_period` and `days_between` read a time-zone-aware timestamp in UTC whatever the machine's time zone. An event at `2024-06-30T20:00Z` belongs to June on every machine;
- the configuration is locked once the connection is open, so no query can change these settings.

Operators can also cap the session. A limit that is not set keeps DuckDB's default (about 80% of RAM, every core) or sets no time limit.

| Environment variable | Python (`RuleLimits` field) | Meaning |
|---|---|---|
| `AKAD_DUCKDB_MEMORY_LIMIT` | `memory_limit` | Most memory DuckDB may use, as a DuckDB size such as `2GB` or `512MiB` |
| `AKAD_DUCKDB_THREADS` | `threads` | Number of threads DuckDB may use (1 or more) |
| `AKAD_RULE_TIMEOUT_SECONDS` | `timeout_seconds` | Longest time one rule may run. A rule that runs longer is stopped and reported as `ERROR`, naming the rule |

The environment variables apply to `akad validate` and the SDK. In Python, pass `rule_limits=RuleLimits(...)` (from `akad.rules.context`) to `validate()` or `validate_dataframe()` in `akad.engine`; a field left `None` falls back to its environment variable. An invalid value (`AKAD_DUCKDB_THREADS=many`) makes the rules report `ERROR` with a message that names the variable.

## The expression language

Every `where`, `when`, `expect`, `requires`, `match_where`, and `cond` expression uses a compact, Python-like syntax. Akad parses each expression and validates every token and AST node against a strict allowlist. **No raw SQL or Python from a contract is ever executed.** Any construct outside the allowlist is rejected at load time, so `akad check` catches it immediately.

Allowed constructs:

- column names (optionally prefixed; see below), numbers, strings (`'grocery'`), `True`, `False`;
- `and`, `or`, `not`;
- `==`, `!=`, `<`, `<=`, `>`, `>=`;
- `in` and `not in` with a tuple or list of literals: `price_band in (1, 2)`;
- `+`, `-`, `*`, `/`;
- the built-in functions below.

Disallowed: any other function call, chained attributes such as `a.b.c`, indexing, lambdas, and `None` (use `isnull(x)` instead).

Numbers must be finite: a literal that overflows, such as `1e999`, is rejected at load time, and an integer must lie between -(2^127 - 1) and 2^127 - 1 (the range DuckDB holds exactly). Division by zero gives `NULL` (so an assertion that divides by zero is a violation and a guard that does is false), in `row_rules`, the other SQL sections and `business_rules` alike; before 3.3.0 the SQL sections gave infinity or NaN. An expression may be at most 10,000 characters long and nest at most 100 levels deep (every operand, operator, comparison and call is a level, so `a + b + c` is three levels deep). Split a longer expression into several rules.

| Function | Meaning | Example |
|---|---|---|
| `period_of(d)` | The period (its first day) that contains date `d`: the month at month grain, the Monday of the week at week grain, and so on | `period_of(right.change_date) == left.period` |
| `period_end(d)` | The last calendar day of the period of `d` | `right.order_date <= period_end(left.period)` |
| `days_in_period(d)` | The number of days in the period of `d` | `units_sold <= daily_capacity * days_in_period(period)` |
| `days_between(a, b)` | Whole days from date `a` to date `b` | `days_on_shelf == days_between(o.first_open, period_end(period))` |
| `isnull(x)` | True if `x` is missing | `isnull(shipped_date) or shipped_date >= order_date` |
| `notnull(x)` | True if `x` is present | `notnull(contract_end)` |
| `coalesce(a, b, ...)` | The first value that is present | `coalesce(o.first_open, period_end(period))` |
| `add_months(d, n)` | Date `d` moved by `n` calendar months | `contract_end >= add_months(contract_start, 4)` |
| `min(a, b, ...)` | The smallest of the values on one row | `min(s.contract_end, period_end(period))` |
| `max(a, b, ...)` | The largest of the values on one row | `max(0, days_between(start, end) + 1)` |
| `round(x, n)` | `x` rounded to `n` decimal places | `round(stock_value, 2) == round(stock_qty * unit_cost, 2)` |

Notes on the last four functions:

- `add_months` preserves the day of the month when the target month contains it, and otherwise clamps to the last day of the target month (for example, adding 1 month to January 31 yields the last day of February). `n` may be negative.
- `min` and `max` compare two or more values within a single row (distinct from the `min:` and `max:` aggregate measures, which operate across rows). They accept numbers or dates and return `NULL` if any argument is `NULL`; wrap nullable inputs in `coalesce` to provide a fallback.
- `round` uses half-away-from-zero rounding, with `n` as an integer from `0` to `10`. Use it wherever `tolerance` does not apply, such as inside a guard.

**Text functions** (since 3.4.0). These work in `business_rules` too, with the same results: the SQL sections run them on DuckDB, business rules on PyArrow, and the two are tested against each other, NULLs and non-ASCII text included.

| Function | Meaning | Example |
|---|---|---|
| `matches(x, 'regex')` | True if the whole of `x` matches the RE2 regular expression (a full match; write `'.*abc.*'` to search) | `matches(sku, r'[A-Z]{3}-\d{4}')` |
| `length(x)` | The number of characters (Unicode code points, not bytes) | `length(trim(name)) >= 2` |
| `lower(x)`, `upper(x)` | `x` in lower / upper case, per character (Unicode) | `upper(currency) in ('MYR', 'USD')` |
| `trim(x)` | `x` without leading and trailing ASCII whitespace (space, tab, newline, carriage return, vertical tab, form feed) | `trim(code) == code` |
| `starts_with(x, 'p')` | True if `x` begins with `p` | `starts_with(sku, 'TOY')` |
| `ends_with(x, 's')` | True if `x` ends with `s` | `not ends_with(email, '.invalid')` |

- `x` is any text expression; a function applied to a number or a date is an error (the clause reports `ERROR`). The pattern, prefix and suffix are string literals.
- Each function gives `NULL` for a `NULL` argument, so by the NULL rule `matches(code, '...')` fails on a row whose `code` is `NULL`; write `isnull(code) or matches(code, '...')` to accept it.
- A pattern uses RE2 syntax (no look-around, no backreferences; see [`quality`](./contract-reference.mdx#quality-nulls-duplicates-bounds-and-value-checks)) and is compiled when the contract loads; an invalid one, or one longer than 1,000 characters, is a contract load error.
- Expression strings follow Python's string literal rules, so a backslash starts an escape (`'\b'` is a backspace). Write a pattern with backslashes as a raw string, `r'\d+'`, and quote the whole expression in YAML with single quotes or a block scalar (`>-`), not double quotes.

**Prefixes** disambiguate which row or dataset a column belongs to. Unprefixed names resolve according to the table below:

| Where | Prefixes | A bare name means |
|---|---|---|
| `match_where` of `exists`, `not_exists`, `lookup`, and of `when_exists` | `left.` and `right.` | not allowed: always write the prefix |
| `where` on a side or a lookup | none needed | that side's or lookup's own row |
| `compare` `expect` | `<side>.<measure>`, for example `s.regular` | a `by` column |
| `lookup` `expect` | `<lookup>.<measure>`, for example `o.first_open` | a column of the left row |
| `aggregate` `expect` | none | a measure name or a `group_by` column |
| `row_rules` `where`, `expect` | none | a column of the row |
| `compare_previous` | `cur.` and `prev.` | `cur`, but in `previous.where` it means `prev` |
| `continuity` `when_previous` | none | the row of the earlier month |
| `transition` `when`, `requires` | `cur.` and `prev.` | `cur` |
| `max_run` `cond`, `requires_run.cond` | none | the row of the month |

### The NULL rule

- A **guard** (`where`, `when`, `match_where`, `when_previous`, `cond`) that evaluates to `NULL` is treated as false: the row is skipped.
- An **assertion** (`expect`, `requires`) that evaluates to `NULL` is treated as a **violation**.

When `NULL` is an acceptable outcome, allow it explicitly: `isnull(end_date) or end_date >= start_date`.

Two more cases follow from the same rule:

- A **measure** (`sum`, `min`, `max`) skips `NULL` values. If every row it reads holds `NULL`, the measure is `NULL`, not `0`, so the assertion that uses it fails. The result names the measure: `measure "left" is NULL in 1 of these key(s) because every value it read is NULL; set null_as_zero: true on the measure to count NULL as 0`. Add `null_as_zero: true` to a measure to count `NULL` values as `0`. `count` never returns `NULL` and does not take `null_as_zero`.
- A **key** (an entity key from `periods.keys` or `key`, and `on` / `by` columns) matches `NULL` to `NULL`: rows whose key holds `NULL` are one entity of their own, not rows that match nothing. Their next month is found, their previous month is compared, and an `exists` row with a `NULL` `on` value matches a right row with a `NULL` there. The result says how many rows that concerns, for example `2 row(s) of 'snapshot' have a NULL in key ['product_id']; NULL is matched as a key value of its own (NULL matches NULL)`. Add `nullable: false` on the key column if a `NULL` key is a defect.

`business_rules` run on pandas but follow the same rule: an expression that evaluates to `NULL` is a violation, whatever the column dtype (numpy `float64` with `NaN`, nullable `Float64`/`Int64`/`boolean`, `object` with `None`, the pandas `str` dtype, or `ArrowDtype`). `and`, `or` and `not` use three-valued logic, so `NULL or true` is true and `NULL and false` is false. `NaN` counts as `NULL`.

## Row rules

A row rule asserts a condition across every row of a dataset, or across the subset selected by a guard: *for every row where `where` is true, `expect` must hold*.

```yaml
row_rules:
  - name: SHOP-01
    description: A seasonal product is on sale.
    where:  "category == 'seasonal'"
    expect: "on_sale"

  - name: SHOP-02
    description: The unit cost is above zero.
    expect: "unit_cost > 0"
    tolerance: {round: 2}

  - name: SHOP-03
    description: A fragile product is in price band 2 or 3, unless overridden.
    where:  "category == 'fragile'"
    expect: "price_band >= 2"
    severity: soft
    override_column: manual_price_flag
```

| Field | Meaning |
|---|---|
| `dataset` | The dataset the rule reads. Default `snapshot`, the primary dataset. |
| `where` | Optional guard. Rows where it is false or NULL are not checked. |
| `expect` | The assertion. A row where it is false or NULL is a violation. |
| `key` | Optional: the columns that name a violating row in the result. |

Names in `where` and `expect` refer to columns of the row. Both clauses support every function in the expression language, such as `round(stock_value, 2) == 0` in a guard or `contract_end >= add_months(contract_start, 4)` in an assertion.

**Keys.** Violating rows are reported by `key` if specified, otherwise by the dataset's `periods.keys` plus the period column. If neither is configured, rows are reported by 1-based row number (`{"row": 17}`) within the checked rows. Duplicate keys are counted once.

*Worked example.* In `2024-06`, product P1 has `category = 'seasonal'` and `on_sale = false`, P2 has `category = 'seasonal'` and `on_sale = NULL`, and P3 has `category = NULL`. `SHOP-01` fails for P1 (assertion is false) and P2 (assertion is `NULL`). P3 is skipped because its guard evaluates to `NULL`.

### `row_rules` or `business_rules`?

Both express row-level checks and read `NULL` the same way. `business_rules` (introduced in release 2.0) evaluate on pandas, so they run on the core install without DuckDB. `row_rules` compile to SQL on DuckDB like the other sections on this page.

| | `business_rules` | `row_rules` |
|---|---|---|
| Language | Python-like expression: columns, `col('name')`, `and`/`or`/`not` (also `&`, `\|`, `~`), comparisons, `in`, `+ - * / // %`, `isnull`, `notnull`, `abs`, `coalesce`, and the text functions `matches`, `length`, `lower`, `upper`, `trim`, `starts_with`, `ends_with` | expression language on this page |
| Guard | none (write `not guard or assertion`) | `where`; a `NULL` guard skips the row |
| Assertion evaluates to `NULL` | counted as a violation | counted as a violation |
| Rounding | `tolerance` | `tolerance` and `round(x, n)` |
| Calendar months | none | `add_months`, `period_of`, `period_end` |
| Checked when the contract loads | grammar, length and depth | grammar, length and depth |
| Result | violation count (or `violating_keys` when `key` is set) | sorted `violating_keys` |
| Requires DuckDB | no | yes |

Prefer `row_rules` for new contracts that need `round(x, n)` inside an expression or calendar-month logic. Keep `business_rules` when a contract must run without DuckDB.

In a business rule, `None` is refused (write `isnull(x)` or `notnull(x)`), division by zero (`/`, `//`, `%`) gives `NULL` as in `row_rules` (before 3.3.0 it gave infinity, or an error on an `object` column), `*` and `%` refuse text (so `'x' * 100000000` cannot allocate memory), and an expression may be at most 10,000 characters long and 100 levels deep, as in the expression language. On an empty dataset each business rule reports `SKIPPED`, so `fail_on_skipped` catches it.

## Aggregate rules

Aggregate rules group a single dataset by `group_by`, compute named **measures** per group, and assert `expect` on each group. Each measure applies `sum`, `count`, `min`, or `max` to a column with an optional `where` filter (`count: "*"` counts rows).

```yaml
aggregate_rules:
  - name: SHOP-04
    description: Net sales are web and store sales less returns and discounts.
    dataset: totals                   # default: snapshot
    group_by: [period]
    measures:
      gross:     {sum: amount, where: "account in ('SALES_WEB', 'SALES_STORE')"}   # both sales channels
      returns:   {sum: amount, where: "account == 'RETURNS'"}
      discounts: {sum: amount, where: "account == 'DISCOUNTS'"}
      net:       {sum: amount, where: "account == 'NET_SALES'"}
    expect: "net == gross - returns - discounts"
```

*Worked example.* In `2024-05`, `totals` records `SALES_WEB = 700`, `SALES_STORE = 300`, `RETURNS = 80`, `DISCOUNTS = 40`, and `NET_SALES = 900`. The left side evaluates to `900`, while the right side is `1,000 - 80 - 40 = 880`, so the rule fails for `{period: 2024-05}`.

For an empty group, `sum` and `count` return `0`, whereas `min` and `max` return `NULL`. An `expect` expression that references `min` or `max` on an empty group fails unless wrapped in `coalesce`. A group whose rows all hold `NULL` in a measure's column gives `NULL` for `sum`, `min` and `max`, and the rule fails unless the measure sets `null_as_zero: true` (see [The NULL rule](#the-null-rule)):

```yaml
    measures:
      returns: {sum: amount, where: "account == 'RETURNS'", null_as_zero: true}   # a NULL amount counts as 0
```

**Periods without rows.** When `group_by` contains the period column, every period of the dataset's batch is checked, including a period in which the dataset has no rows (a month missing from `totals`). Such a period is evaluated as empty groups: `sum` and `count` are `0`, `min` and `max` are `NULL`. If `group_by` has other columns, the empty period gets one group per combination of their values that occurs in the batch; a period that has rows is not filled in. Without `--periods`, the batch runs from the dataset's first to its last period, so a gap inside the data is checked. Periods outside `effective_from` / `effective_to` are not filled in. With `expect: "n > 0"` and `n: {count: "*"}`, a month missing from `totals` fails with `{period: 2024-06}`.

**`unique`** flags compound keys that appear more than once. It cannot be combined with `measures`, `expect`, or `group_by`.

```yaml
  - name: SHOP-05
    description: An order lists a product once.
    dataset: orders
    unique: [order_id, product_id]
```

*Worked example.* Order O7 lists product P1 twice. The rule fails for `{order_id: O7, product_id: P1}`.

## Reconciliation rules

Reconciliation rules compare totals or rows across two or more datasets. All five kinds support `source`, `severity`, and the other [common fields](#fields-every-rule-accepts).

### `equal`

Asserts that one measure on the left dataset equals one measure on the right dataset for every `by` key. All `by` columns must exist on both sides.

```yaml
reconciliation_rules:
  - name: SHOP-06
    description: The units in the snapshot equal the units reported in totals, month by month.
    kind: equal
    left:  {dataset: snapshot, measure: {sum: stock_qty}}
    right: {dataset: totals, where: "account == 'UNITS_IN_STOCK'", measure: {sum: amount}}
    by: [period]
    tolerance: {abs: 2, round: 0}
```

*Worked example.* In `2024-02`, the snapshot sums to `8,500` units while `totals` sums to `8,470`. Because the two totals differ by more than `2`, `{period: 2024-02}` is reported.

### `compare`

Computes named measures on two or more named sides (`s` and `g` below) and evaluates an arbitrary `expect` expression over `<side>.<measure>` references.

```yaml
  - name: SHOP-07
    description: Units in all price bands, less returned units, cover the listed units.
    kind: compare
    by: [period]
    sides:
      s:
        dataset: snapshot
        measures:
          regular: {sum: stock_qty, where: "price_band in (1, 2)"}
          listed:  {sum: stock_qty, where: "not discontinued"}
          premium: {sum: stock_qty, where: "price_band == 3"}
      g:
        dataset: totals
        measures:
          returned: {sum: amount, where: "account == 'UNITS_RETURNED'"}
    expect: "s.regular + s.premium - g.returned >= s.listed"
```

*Worked example.* In `2024-04`, `s.regular` is `400`, `g.returned` is `20`, `s.listed` is `500`, and `s.premium` is `100`. The left side is `400 + 100 - 20 = 480` and the right side is `500`, so the rule fails for `{period: 2024-04}`.

### `exists` and `not_exists`

- `exists`: every selected left row must match at least one right row on `on` keys **and** satisfy `match_where`.
- `not_exists`: no selected left row may match any right row on `on` keys with a true `match_where`.

`match_where` is evaluated as part of the join condition rather than as a post-filter, so a right row that fails `match_where` does not count as a match.

```yaml
  - name: SHOP-08
    description: A product on sale has a supplier contract that has started.
    kind: exists
    left:  {dataset: snapshot, where: "on_sale"}
    right: {dataset: suppliers}
    on: [product_id]
    match_where: "right.contract_start <= period_end(left.period)"

  - name: SHOP-09
    description: A clearance price change puts a product with stock on sale.
    kind: not_exists
    left:  {dataset: snapshot, where: "stock_qty > 0 and (isnull(on_sale) or not on_sale)"}
    right: {dataset: price_changes, where: "reason != 'correction' and reason != 'supplier'"}
    on: [product_id]
    match_where: >-
      period_of(right.change_date) == left.period
      and not (left.category == 'grocery' and right.reason == 'rounding')
```

<Callout type="info" title="The `on` key">

YAML 1.1 reads a bare `on:` as the boolean `true`. Akad recognises this and treats it as `on`, so both `on: [product_id]` and `"on": [product_id]` work.

</Callout>

Notice how `SHOP-09`'s guard explicitly handles a missing flag: `not on_sale` alone evaluates to `NULL` when `on_sale` is `NULL`, and a `NULL` guard skips the row—meaning a product with a clearance price change and a null flag would otherwise go unchecked.

*Worked examples.* For `exists`: product P7 has `on_sale = true` in `2024-05`, but `suppliers` has no contract for P7 that started on or before `2024-05-31`, so `{product_id: P7, period: 2024-05}` fails. For `not_exists`: product P9 has stock and is not on sale while `price_changes` contains a clearance change for P9 in that month, so P9 fails.

### `lookup`

For each selected left row, computes aggregate measures from matching rows in one or more auxiliary datasets, then evaluates `expect` against the left row. Each lookup defines a `name`, `dataset`, `on` keys, optional `where` and `match_where` filters, and `measures`.

```yaml
  - name: SHOP-10
    description: Days on the shelf equal the days since the oldest order not shipped, unless a supplier contract has ended.
    kind: lookup
    left: {dataset: snapshot}
    lookups:
      - name: o
        dataset: orders
        on: [product_id]
        match_where: >-
          right.order_date <= period_end(left.period)
          and isnull(right.shipped_date)
        measures: {first_open: {min: order_date}}
      - name: sup
        dataset: suppliers
        on: [product_id]
        match_where: "notnull(right.contract_end)"
        measures: {n: {count: supplier_id}}
    expect: "sup.n > 0 or days_on_shelf == coalesce(days_between(o.first_open, period_end(period)), 0)"
```

*Worked example.* In `2024-06`, product P3 has `days_on_shelf = 14` and no ended contract (`sup.n = 0`). Its oldest order not shipped was placed on `2024-06-12`, and `days_between(2024-06-12, 2024-06-30)` is `18`, so P3 fails.

**Lookups are independent.** One lookup cannot reference another lookup's output, so chained lookups (for example, counting price changes between the oldest open order and month end) are not supported. When a lookup matches no rows, `sum` and `count` return `0` while `min` and `max` return `NULL`. When it matches rows whose values are all `NULL`, `sum`, `min` and `max` return `NULL` unless the measure sets `null_as_zero: true`. Each left row gets its own lookup values, even when two left rows hold the same values.

### `by` and `on`, one-sided keys and `missing`

- `by` (`equal`, `compare`) specifies **grouping columns**: each side is aggregated per `by` value before the sides are compared. All `by` columns must exist on both sides.
- `on` (`exists`, `not_exists`, `lookup`) specifies **join columns**: a left row and a right row match when all `on` columns are equal, `NULL` matching `NULL`.

For `equal` and `compare`, the evaluated key set is the union of `by` keys present on **either** side, so a key present on one side and empty on the other is still checked. By default (`missing: zero`), a side with no rows for a given key contributes `0` for `sum` and `count` and `NULL` for `min` and `max`. That way, a month with no price band 3 products and a total of `0` in `totals` passes, while a truncated extract with a lower total still fails. Set `missing: violation` to also flag any key absent from one side. A side that has rows for the key but only `NULL` values in the measure's column contributes `NULL`, not `0`: an all-`NULL` quantity column does not reconcile with a zero total unless the measure sets `null_as_zero: true`. A `NULL` `by` value is a key of its own.

## Temporal rules

Temporal rules evaluate an entity across consecutive months. The previous month is always **matched by entity key and calendar month (`t - 1`)**—never by row order—so a missing month is never silently bridged. A `NULL` in the entity key matches `NULL`, so rows with the same key, `NULL` included, are one entity (see [The NULL rule](#the-null-rule)).

### `continuity`

Every entity whose row in month `t - 1` satisfies `when_previous` must also have a row in month `t`.

```yaml
temporal_rules:
  - name: SHOP-11
    description: A listed product with stock in one month has a row in the next.
    kind: continuity
    dataset: snapshot
    when_previous: "stock_qty > 0 and status == 'listed'"
```

*Worked example.* Product P5 is listed with stock in `2024-03` but has no row in `2024-04`. The rule reports `{product_id: P5, period: 2024-04}` (the missing month). A product that is withdrawn should record that state in its final row (for example, `status: withdrawn`) before dropping out.

Note the boundary cases: the month after the last month of the batch is never checked. The month before the batch is read, so with `--periods 2024-06` a product that is listed in May and has no June row is reported for June. A row further back than that is not.

### `compare_previous`

Evaluates `expect` over the current month's row (`cur.`) and the matching entity's row from one month earlier (`prev.`). Set `key` to override the dataset's default `periods.keys`, and use `current` and `previous` to filter each side.

```yaml
  - name: SHOP-12
    description: Goods received by a warehouse match the goods it ordered a month earlier.
    kind: compare_previous
    dataset: flows
    key: [warehouse]
    current:  {where: "line == 'received'"}
    previous: {where: "line == 'ordered'"}
    expect: "cur.amount == prev.amount"
```

*Worked example.* Warehouse W2 orders `800` in `2024-01` and receives `760` in `2024-02`, reporting `{warehouse: W2, period: 2024-02}`. The same is reported with `--periods 2024-02`, because the month before the batch is read. If W2 has no row in `2024-01`, `2024-02` is **not checked** because there is no prior row to compare against (use `continuity` to catch gaps). If a checked row finds more than one previous row for its key, the rule reports `ERROR` with the number of such keys—narrow `key` or `previous.where`. Repeated previous rows that no checked row uses are not an error. The check is part of the rule's own query, so it costs no extra pass over the dataset.

### `max_run`

Asserts that `cond` holds for at most `max` consecutive months, reporting every month beyond the limit.

```yaml
  - name: SHOP-13
    description: A product stays on sale at most three months in a row.
    kind: max_run
    dataset: snapshot
    cond: "on_sale"
    max: 3
```

*Worked example.* Product P2 has `on_sale = true` from `2024-01` through `2024-05`. Months `2024-04` and `2024-05` are the 4th and 5th consecutive months, so both are reported. A missing month or a `NULL` `cond` resets the run. Runs are counted only within the validated batch (see [Limits](#limits)).

## Transition rules

Transition rules govern how a **state column** (such as a flag, price band, or status) changes from `from` in month `t - 1` to `to` in month `t`. Akad pairs consecutive months by `periods.keys` (required for transition rules); use `cur.` and `prev.` to reference the two rows.

A transition is selected whenever `state` moved from `from` to `to`, `when` (if set) is true, and `when_exists` (if set) finds a matching row. Selected transitions must satisfy one or more of:

- `forbid: true`: the transition is never permitted.
- `requires`: the expression must evaluate to true on the later row.
- `requires_run`: `cond` must have held for at least `min` consecutive months ending in the transition month.

### `forbid`, with `when_exists`

```yaml
transition_rules:
  - name: SHOP-14
    description: A listed product with a new order in the month is not withdrawn.
    dataset: snapshot
    state: status
    from: listed
    to: withdrawn
    when_exists:
      dataset: orders
      on: [product_id]
      match_where: "period_of(right.order_date) == left.period"   # left = the later row
    forbid: true
```

*Worked example.* P4 is listed in 2024-02, withdrawn in 2024-03, and `orders` has an order for P4 dated 2024-03-12. The change is forbidden. Reported: `{product_id: P4, period: 2024-03}`.

### `requires` and `requires_run`

```yaml
  - name: SHOP-15
    description: A discontinued seasonal product returns only after three months with stock that is not old.
    dataset: snapshot
    state: discontinued
    from: true
    to: false
    when: "category == 'seasonal'"
    requires_run: {cond: "stock_qty > 0 and days_on_shelf < 100", min: 3}
```

*Worked example.* Product P6 returns (`discontinued` becomes false) in `2024-05`, with `cond` true from `2024-04` through `2024-05` and false in `2024-03`. That 2-month run is shorter than `min: 3`, so P6 is reported for `2024-05`. A missing month or a `NULL` `cond` breaks the run.

**Batch window requirement.** A run of `min` months ending in month `t` can only be verified when `t` is at least `min - 1` months after the start of the batch of the rule's own dataset; transitions in earlier months are skipped. Another dataset that starts earlier does not move this start. For example, with a batch starting at `2024-01` and `min: 3`, the first evaluated month is `2024-03`. Start the batch early enough to cover the full lookback window.

A rule may combine `requires` and `requires_run` (both must hold). Use `forbid` for transitions that are never allowed.

### `allowed_transitions`

Instead of specifying `from` and `to`, list every permitted `[from, to]` pair. Any other change in the state column is flagged as a violation; an empty list makes the column immutable. `when` and `when_exists` still filter which rows are checked. `allowed_transitions` cannot be combined with `from`, `to`, `forbid`, `requires`, or `requires_run`.

```yaml
  - name: price_band_moves
    dataset: snapshot
    state: price_band
    allowed_transitions: [[1, 2], [2, 1], [2, 3], [3, 1]]     # 1 -> 3 and 3 -> 2 are not allowed
```

**`NULL` states.** `from`, `to` and either state of an `allowed_transitions` pair may be `null`, for a change from or to a missing state: `from: null` with `to: 2` selects a state that is set for the first time, and `allowed_transitions: [[null, 2], [2, 3]]` lets a missing price band become `2` but flags `2 -> null`. A state that stays `NULL` is not a change. `from` and `to` must both be written, `null` included.

## Fields every rule accepts

Every rule in the five sections, and every entry of `business_rules`, accepts these.

| Field | Meaning |
|---|---|
| `name` | Required, and unique across `business_rules` and all rule sections. |
| `description` | Free text. |
| `source` | The clause the rule enforces: one mapping or a list. See below. |
| `severity` | `hard` (default) or `soft`. |
| `override_column` | A flag column. Rows where it is set are skipped. Needs `severity: soft`. |
| `effective_from`, `effective_to` | The dates between which the rule is in force. |
| `tolerance` | `round` and `abs` for the comparisons of the rule. |
| `on_fail` | `fail` (default) or `warn`. A violated rule with `warn` reports `WARN`, which does not make the run a breach. See [`on_fail`](./contract-reference.mdx#on_fail-and-violation-limits). |

`business_rules` and `row_rules` also accept a violation limit, `max_violations` or `max_violation_percentage`: the rule passes while its violating rows are within it. A row rule counts violating rows (not distinct keys) out of the rows its `where` selects in the batch. See [Violation limits](./contract-reference.mdx#violation-limits-max_violations-and-max_violation_percentage).

```yaml
row_rules:
  - name: cost_within_range
    where: "category == 'toys'"
    expect: "unit_cost >= 5.0 and unit_cost <= 80.0"
    max_violation_percentage: 2     # up to 2% of toy rows may fall outside the range
    on_fail: warn                   # and beyond that it is a warning, not a breach
```

### `source`

```yaml
source:
  doc: shop2024stockpolicy            # required
  ref: "OPS/POL 07"
  clause: POL-S4.2(a)
  status: VERIFIED                    # required
  version_date: 2024-01-15            # optional
  quote_sha256: "ab12..."             # optional: hash of the clause text
```

`status` says how well the clause is evidenced:

| Status | Meaning |
|---|---|
| `VERIFIED` | The clause text was read in the primary document. |
| `SECONDARY` | It was read in a secondary source. |
| `UNVERIFIED-NUM` | The clause exists, but its number is unconfirmed. |
| `INFERRED` | No clause: the rule is a precondition or a consequence. |

The source is copied into the rule's result and into `akad trace`.

### `severity` and `override_column`

`severity` is about rows, not about the run: to report a violated rule without making a breach, use `on_fail: warn`.

A `soft` rule represents a rebuttable presumption that an analyst can override row by row. Rows where `override_column` is `true` are excluded from validation; a `NULL` value counts as **not** overridden. In `business_rules` the column may hold booleans, the numbers `1` and `0`, or the text `true`/`false`, `yes`/`no`, `y`/`n` or `1`/`0` in any case; any other value makes the rule report `ERROR`, naming the row position of the first such value (never the value itself). `override_column` is supported on every rule type except `equal` and `compare` reconciliation rules (which operate on aggregated totals rather than rows). On `aggregate_rules`, overridden rows are filtered out before measures are computed. The column must exist in the rule's dataset. Setting `severity: soft` on its own does not change how failures are reported.

```yaml
business_rules:
  - name: SHOP-03
    expression: "not (category == 'fragile') or price_band >= 2"
    severity: soft
    override_column: manual_price_flag       # a buyer's reason to keep a fragile product in band 1
```

### `effective_from` and `effective_to`

A rule applies to month `t` whenever `effective_from` is on or before the **last** day of `t` and `effective_to` is on or after the **first** day of `t`—so a rule effective from `2024-12-05` applies to December 2024 and all subsequent months.

Months outside the effective window are skipped. On datasets without a period column, these dates have no effect. On `business_rules`, using `effective_from` or `effective_to` requires a configured `periods` section and period column; otherwise the rule reports `ERROR`.

### `tolerance`

```yaml
tolerance: {abs: 0.01, round: 2}
```

- `round`: rounds both sides of each numeric comparison to this many decimal places first.
- `abs`: maximum absolute difference still considered equal. With `abs: e`, `a == b` reads as `abs(a - b) <= e`, `a != b` as `abs(a - b) > e`, `a <= b` as `a <= b + e` and `a >= b` as `a >= b - e`; strict `<` and `>` receive no slack. It must be a finite number of 0 or more: `.inf` and `.nan` are rejected at load time.

`tolerance` applies to **every numeric comparison in the rule's assertion** (`expect`, `requires`, or a business rule's `expression`). Comparisons over strings, booleans, or dates are untouched, so in `category == 'grocery' or stock_value <= cap`, only the second comparison is rounded. `tolerance` does not apply to guards or `in` expressions (use `round(x, n)` inside a guard). A `NULL` side still makes the comparison `NULL`. Rules without an assertion (`unique`, `exists`, `not_exists`, `continuity`, `max_run`, `forbid`) ignore `tolerance`.

`business_rules` apply `tolerance` exactly as `row_rules` do, so the same expression and tolerance give the same violating rows on pandas and on DuckDB. A comparison counts as numeric when both sides are numbers (by the column's dtype); `round` rounds half away from zero on the stored value, as DuckDB's `ROUND` does (a float `2.675` is stored just below 2.675 and rounds to `2.67`; a literal written as `2.675` rounds to `2.68`), and leaves whole-number columns as they are. Before release 3.3, `business_rules` accepted `tolerance` but ignored it.

```yaml
business_rules:
  - name: value_matches
    expression: "stock_qty * unit_cost == stock_value"
    tolerance: {abs: 0.05}        # rows within 0.05 of the stock value pass
```

## Results

Each rule produces a standard clause result enriched with three optional fields:

| Field | Meaning |
|---|---|
| `rule_id` | The rule's `name`. |
| `source` | The rule's source clause(s), normalized as a list. |
| `violating_keys` | The keys that violated the rule. |

`violating_keys` is **sorted** and capped at `--max-keys` (default `20`; `0` returns all). The count in `observed` (for example, `{"violating_keys": 37}`) always reflects the full count. These fields are omitted when unset, keeping output from older contracts unchanged.

A violated rule is `FAIL`, or `WARN` with `on_fail: warn`. A row rule with a violation limit adds `violating_rows`, `total_rows` and `percentage` to `observed`, and is `PASS` while the violating rows are within the limit.

If a rule cannot execute—due to a missing column, unreadable dataset, missing period configuration, missing DuckDB, or running past `AKAD_RULE_TIMEOUT_SECONDS`—it reports `ERROR` with the cause in `message`. An `ERROR` never counts as a pass and causes the overall run to exit with status `ERROR` (exit code `2`) if no other clause failed. If another clause failed, the status is `BREACH` (exit code `1`) and the errored clause is still listed; `on_error: fail` then still raises `DataContractEvaluationError` in the SDK (unless `on_breach: fail` raises `DataContractBreachError` first).

What the keys are:

| Rule | Key columns |
|---|---|
| row | `key`, else the dataset's `periods.keys` plus its period column, else the row number (`row`) |
| aggregate, `unique` | the `unique` columns |
| aggregate, measures | the `group_by` columns (`violated: true` if there are none) |
| `equal`, `compare` | the `by` columns |
| `exists`, `not_exists`, `lookup` | the left dataset's `periods.keys`, plus its period column; the `on` columns if it has no keys |
| `continuity` | the entity key, and the month that is missing |
| `compare_previous`, `max_run` | the entity key and the month of the violation |
| transition | the entity key and the month of the change |

Months in keys are written `2024-06`.

```json
{
  "clause_type": "transition_rule",
  "clause_target": "SHOP-14",
  "status": "FAIL",
  "expected": {"violating_keys": 0, "assertion": "status listed -> withdrawn: never"},
  "observed": {"violating_keys": 1},
  "message": "Rule \"SHOP-14\" violated by 1 key(s) [POL-S4.7]",
  "rule_id": "SHOP-14",
  "source": [{"doc": "shop2024stockpolicy", "ref": "OPS/POL 07", "clause": "POL-S4.7", "status": "VERIFIED"}],
  "violating_keys": [{"product_id": "P4", "period": "2024-03"}]
}
```

## `akad trace`

`akad trace` outputs a traceability matrix mapping each rule to the clause(s) it enforces, with one row per rule–clause pair. Rules without a `source` appear as `NO-SOURCE` so coverage gaps are immediately visible. No dataset is required to run `akad trace`.

```bash
akad trace -c contracts/shop.yaml            # CSV on stdout
akad trace -c contracts/shop.yaml -f md -o trace.md
```

```text
clause,doc,ref,status,rule,rule_type,severity,effective_from,effective_to,on_fail
BUY-2(d),shop2023buyingguide,BUY/GD 03,VERIFIED,SHOP-08,reconciliation,hard,,,fail
POL-S3.1,shop2024stockpolicy,OPS/POL 07,VERIFIED,SHOP-04,aggregate,hard,,,fail
POL-S4.2(a),shop2024stockpolicy,OPS/POL 07,VERIFIED,SHOP-01,business,hard,,,fail
PACK-5.4,shop2022packingnotes,PACK 2,SECONDARY,SHOP-03,business,soft,,,fail
,,,NO-SOURCE,SHOP-05,aggregate,hard,,,fail
```

## Limits

- **One grain per contract.** All periodic datasets of a contract share `periods.grain`; a daily dataset cannot be checked against a monthly one by period. `add_months` always moves by calendar months, whatever the grain.
- **Runs that start before the batch are under-counted.** `max_run` and `requires_run` count consecutive periods only within the validated batch (the period read before the batch does not count). A sale that began the month before the batch appears one month shorter.
- **One period of look-back.** Temporal and transition rules read the one period before the batch, no more.
- **No chained lookups.** One lookup cannot reference another lookup's result.
- **No average measure.** Supported aggregate measures are `sum`, `count`, `min`, and `max`.
- **In-memory execution.** Each dataset is loaded into a pandas DataFrame before DuckDB queries it, so size your machine for the largest period range you validate. `AKAD_DUCKDB_MEMORY_LIMIT` caps DuckDB's own working memory, not the DataFrames.
- **`business_rules` have no rounding or calendar functions.** They execute on pandas (without DuckDB) and read `NULL` as the SQL sections do. Use `row_rules` for rounding and calendar-month arithmetic.
- **The primary dataset is always `snapshot`.** An auxiliary dataset cannot use that alias; declaring one under `snapshot` is rejected with an error.
