# Rules across rows, tables and months

`quality` and `business_rules` look at one row or one column at a time. Five more sections share one expression language and run as SQL. The first states row-level rules in that language, and the other four look wider:

- `row_rules` look at **one row** of a dataset.
- `aggregate_rules` look at **groups of rows** of one dataset.
- `reconciliation_rules` look **across datasets**.
- `temporal_rules` look at the **months of one entity**.
- `transition_rules` look at how a **state column changes** from one month to the next.

Contracts without these sections behave exactly as before. This page assumes you know the [contract format](contract-reference.md). The examples come from a financing book (a bank's loans), checked against credit-quality rules. The full contract is [`contracts/example_financing_book.yaml`](https://github.com/ParmenidesSartre/Akad/blob/main/contracts/example_financing_book.yaml).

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

`dataset` is the primary dataset. Rules know it as **`snapshot`**. `datasets` names any further ones, each with the same fields as `dataset`. Akad reads them only if the contract has at least one of the four new rule sections. `snapshot` is a reserved name.

```yaml
dataset: {format: parquet, location: data/snapshot/}      # alias "snapshot"
datasets:
  gl:            {format: parquet, location: data/gl/}    # general ledger totals
  movement:      {format: parquet, location: data/movement/}
  restructuring: {format: parquet, location: data/restructuring/}
  repayment:     {format: parquet, location: data/repayment/}
```

If a further dataset cannot be read, the run goes on. Every rule that needs it reports `ERROR` with the reason.

### Periods

Rules over months need to know which column holds the month, and what identifies one entity.

```yaml
periods:
  column: period          # default: period
  grain: month            # the only grain
  keys:
    snapshot: [facility_id]
    movement: [stage, line]
    gl:       [account]
```

- A dataset with the period column is *periodic*. A dataset without it (here `restructuring` and `repayment`, which carry dates instead) is reached through dates, with `period_of()` and `period_end()` below.
- `keys` gives the entity key of each periodic dataset. Temporal rules use it unless they set their own `key`. Transition rules need it. Reports of violating rows use it.
- A period column may hold `'2024-06'` strings, dates, timestamps, pandas periods or `202406` integers. Akad reads all of them as the first day of the month.

**Which months are checked.** Pass them at run time:

```bash
akad validate -c contracts/financing_book.yaml --periods 2023-12..2024-12   # a range
akad validate -c contracts/financing_book.yaml --periods 2024-06            # one month
```

Without `--periods`, the months are every month from the earliest to the latest present in any periodic dataset. Rows of other months are ignored on every side of every rule. Datasets without the period column are never filtered.

Take care that a month present in one dataset only still counts. If `snapshot` has February but `gl` does not, February is checked, and a rule that compares the two will see a ledger total of 0 for it.

In Python, `DataContractValidator(contract_path=..., periods="2023-12..2024-12")`. A `(first, last)` pair also works.

### Install

```bash
pip install "akad-framework[rules]"
```

The five rule types run as SQL on DuckDB, in the same process as your pipeline. There is no server to run. Without DuckDB, those rules report `ERROR` with this install hint, and `quality`, `business_rules` and the rest keep working.

## The expression language

Every `where`, `when`, `expect`, `requires`, `match_where` and `cond` is written in a small language that looks like Python. Akad parses the text and checks every part against a whitelist. **No SQL or Python from a contract is ever executed.** Anything outside the whitelist is refused when the contract loads, so `akad check` finds it.

Allowed:

- column names, optionally with a prefix (see below), numbers, strings (`'retail'`), `True`, `False`;
- `and`, `or`, `not`;
- `==`, `!=`, `<`, `<=`, `>`, `>=`;
- `in` and `not in` with a list of literals: `stage in (1, 2)`;
- `+`, `-`, `*`, `/`;
- the functions below.

Not allowed: any other function, attribute chains such as `a.b.c`, indexing, lambdas, and `None` (write `isnull(x)`).

| Function | Meaning | Example |
|---|---|---|
| `period_of(d)` | The month (first day) that contains date `d` | `period_of(right.event_date) == left.period` |
| `period_end(d)` | The last calendar day of the month of `d` | `right.due_date <= period_end(left.period)` |
| `days_in_period(d)` | The number of days in the month of `d` | `accrued <= daily_rate * days_in_period(period)` |
| `days_between(a, b)` | Whole days from date `a` to date `b` | `dpd == days_between(u.oldest_due, period_end(period))` |
| `isnull(x)` | True if `x` is missing | `isnull(paid_date) or paid_date > due_date` |
| `notnull(x)` | True if `x` is present | `notnull(moratorium_start)` |
| `coalesce(a, b, ...)` | The first value that is present | `coalesce(u.oldest_due, period_end(period))` |
| `add_months(d, n)` | Date `d` moved by `n` calendar months | `end_date >= add_months(application_date, 6)` |
| `min(a, b, ...)` | The smallest of the values on one row | `min(m.end, period_end(period))` |
| `max(a, b, ...)` | The largest of the values on one row | `max(0, days_between(start, end) + 1)` |
| `round(x, n)` | `x` rounded to `n` decimal places | `round(amount_paid, 2) < round(amount_due, 2)` |

Notes on the last four:

- `add_months` keeps the day of the month where the target month has it, and otherwise uses the last day: `add_months` of 31 January by one month is the last day of February. `n` may be negative.
- `min` and `max` take two or more values of one row. They are not the `min:` and `max:` measures, which run over many rows. If any value is NULL the result is NULL, so wrap a value in `coalesce` to give it a default. They work on numbers and on dates.
- `round` rounds half away from zero. `n` is written as a whole number from 0 to 10. Use it where a `tolerance` does not reach, for example in a guard.

**Prefixes** say which row or table a name comes from. A name without a prefix means the default listed here.

| Where | Prefixes | A bare name means |
|---|---|---|
| `match_where` of `exists`, `not_exists`, `lookup`, and of `when_exists` | `left.` and `right.` | not allowed: always write the prefix |
| `where` on a side or a lookup | none needed | that side's or lookup's own row |
| `compare` `expect` | `<side>.<measure>`, for example `s.ecl12` | a `by` column |
| `lookup` `expect` | `<lookup>.<measure>`, for example `u.oldest_due` | a column of the left row |
| `aggregate` `expect` | none | a measure name or a `group_by` column |
| `row_rules` `where`, `expect` | none | a column of the row |
| `compare_previous` | `cur.` and `prev.` | `cur`, but in `previous.where` it means `prev` |
| `continuity` `when_previous` | none | the row of the earlier month |
| `transition` `when`, `requires` | `cur.` and `prev.` | `cur` |
| `max_run` `cond`, `requires_run.cond` | none | the row of the month |

### The NULL rule

- A **guard** (`where`, `when`, `match_where`, `when_previous`, `cond`) that evaluates to NULL counts as false: the row is not selected.
- An **assertion** (`expect`, `requires`) that evaluates to NULL is a **violation**.

If NULL is fine for you, say so: `isnull(end_date) or end_date >= start_date`.

Row-level `business_rules` still run on pandas, where a comparison with a missing value is false. The two paths can therefore treat a NULL differently. Rules in the five sections of this page always follow the NULL rule above, so a row-level rule that must follow it belongs in `row_rules`.

## Row rules

A row rule states a condition for every row of one dataset, or for the rows a filter selects: *on the rows where `where` is true, `expect` holds*.

```yaml
row_rules:
  - name: RI-05
    description: A facility more than 90 days past due is impaired.
    where:  "dpd > 90"
    expect: "impaired_flag"

  - name: RI-02
    description: The loss allowance is not negative.
    expect: "ecl_amount >= 0"
    tolerance: {round: 2}

  - name: RI-11
    description: More than 30 days past due means stage 2 or 3, unless overridden.
    where:  "dpd > 30"
    expect: "stage >= 2"
    severity: soft
    override_column: sicr_override_flag
```

| Field | Meaning |
|---|---|
| `dataset` | The dataset the rule reads. Default `snapshot`, the primary dataset. |
| `where` | Optional guard. Rows where it is false or NULL are not checked. |
| `expect` | The assertion. A row where it is false or NULL is a violation. |
| `key` | Optional: the columns that name a violating row in the result. |

Names in `where` and `expect` are columns of the row. A rule may use every function of the expression language, for example `round(ecl_amount, 2) == 0` in a guard or `end_date >= add_months(start_date, 6)` in an assertion.

**Keys.** A violating row is reported by its key: `key` if the rule gives one, else the dataset's entry in `periods.keys` plus the period column. A dataset with neither is reported by row number (`{"row": 17}`, counted from 1 among the rows checked). Rows with the same key count once.

*Worked example.* In 2024-06, F1 has `dpd` 120 and `impaired_flag` false, F2 has `dpd` 120 and no value in `impaired_flag`, and F3 has no value in `dpd`. RI-05 fails for F1 (the assertion is false) and for F2 (the assertion is NULL). F3 is not checked, because its guard is NULL.

### `row_rules` or `business_rules`?

Both state row-level rules. `business_rules` are the section of release 2.0: pandas evaluates the expression, and existing contracts keep working unchanged. `row_rules` run as SQL like the other sections on this page.

| | `business_rules` | `row_rules` |
|---|---|---|
| Language | pandas expression | the expression language of this page |
| A guard that is NULL | depends on the column type; a NULL truth value under `not` stops the rule with an error | the row is not checked |
| An assertion that is NULL | not counted as a violation | a violation |
| Rounding | none | `tolerance` and `round(x, n)` |
| Calendar months | none | `add_months`, `period_of`, `period_end` |
| Result | number of violating rows | violating keys, sorted |
| Needs DuckDB | no | yes |

Use `row_rules` for new contracts whose columns can be empty, whose amounts need rounding, or whose results should name the rows. Keep `business_rules` where a contract must run without DuckDB.

## Aggregate rules

One dataset, grouped by some columns, each group summarised by **measures**, and an `expect` that must hold for every group. A measure is one of `sum`, `count`, `min`, `max` over a column, with an optional `where` filter. `count: "*"` counts rows.

```yaml
aggregate_rules:
  - name: RI-27
    description: ECL plus the regulatory reserve cover 1% of the floor base, net of stage 3.
    dataset: gl                       # default: snapshot
    group_by: [period]
    measures:
      ecl12: {sum: amount, where: "account in ('ECL_S1', 'ECL_S2')"}   # ECL: expected credit loss allowance
      rr:    {sum: amount, where: "account == 'REG_RESERVE'"}
      base:  {sum: amount, where: "account == 'FLOOR_BASE'"}
      ecl3:  {sum: amount, where: "account == 'ECL_S3'"}
    expect: "ecl12 + rr >= 0.01 * (base - ecl3)"
```

*Worked example.* In 2024-05 the ledger holds ECL_S1 and ECL_S2 of 700 and 300, a reserve of 100, a floor base of 200,000 and ECL_S3 of 10,000. Then `ecl12` is 1,000 and `rr` is 100, so the left side is 1,100. The right side is 0.01 x (200,000 - 10,000) = 1,900. The rule fails for `{period: 2024-05}`.

An empty group has `sum` and `count` of 0. `min` and `max` of nothing are NULL, so an `expect` that uses them is violated unless it applies `coalesce`.

**`unique`** reports compound keys that occur more than once. It cannot be mixed with `measures`, `expect` or `group_by`.

```yaml
  - name: RI-24
    description: A facility has one row per month.
    dataset: snapshot
    unique: [facility_id, period]
```

*Worked example.* Facility F1 appears twice in 2024-03. The rule fails for `{facility_id: F1, period: 2024-03}`.

## Reconciliation rules

These relate two or more datasets. All five kinds take `source`, `severity` and the other [common fields](#fields-every-rule-accepts).

### `equal`

One measure on each side, equal for every `by` key. `by` lists columns that exist on both sides.

```yaml
reconciliation_rules:
  - name: RI-28
    description: The snapshot balance equals gross financing in the ledger, month by month.
    kind: equal
    left:  {dataset: snapshot, measure: {sum: outstanding_balance}}
    right: {dataset: gl, where: "account == 'GROSS_FINANCING'", measure: {sum: amount}}
    by: [period]
    tolerance: {abs: 0.00, round: 2}
```

*Worked example.* In 2024-02 the snapshot sums to 10,000,000.00 and the ledger says 9,990,000.00. Different, so `{period: 2024-02}` is reported.

### `compare`

Named measures on each side, and a free `expect` over them. Name each side (`s` and `g` below) and write `<side>.<measure>`.

```yaml
  - name: RI-29
    description: Book-level ECL and reserve cover 1% of the floor base.
    kind: compare
    by: [period]
    sides:
      s:
        dataset: snapshot
        measures:
          ecl12: {sum: ecl_amount, where: "stage in (1, 2)"}
          base:  {sum: outstanding_balance, where: "not floor_excluded"}
          ecl3:  {sum: ecl_amount, where: "stage == 3"}
      g:
        dataset: gl
        measures:
          rr: {sum: amount, where: "account == 'REG_RESERVE'"}
    expect: "s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)"
```

*Worked example.* In 2024-04, `s.ecl12` is 40,000, `g.rr` is 5,000, `s.base` is 5,000,000 and `s.ecl3` is 20,000. Left: 45,000. Right: 0.01 x 4,980,000 = 49,800. Violated for `{period: 2024-04}`.

### `exists` and `not_exists`

`exists`: every selected left row has at least one right row with equal `on` keys **and** a true `match_where`. `not_exists`: no selected left row has one. The condition is tested inside the match, not afterwards, so a right row that fails `match_where` does not count as a partner.

```yaml
  - name: RI-33
    description: A facility flagged as restructured has a restructuring event on record.
    kind: exists
    left:  {dataset: snapshot, where: "rr_flag"}
    right: {dataset: restructuring}
    on: [facility_id]
    match_where: "right.event_date <= period_end(left.period)"

  - name: RI-34
    description: A qualifying restructuring event sets the CCRIS flag on a stage 2 or 3 facility.
    kind: not_exists
    left:  {dataset: snapshot, where: "stage >= 2 and (isnull(ccris_rr_flag) or not ccris_rr_flag)"}
    right: {dataset: restructuring, where: "not moratorium_only and not akpk_flag"}
    on: [facility_id]
    match_where: >-
      period_of(right.event_date) == left.period
      and not (left.segment == 'retail' and right.retail_rate_increase_rm < 50)
```

!!! note "The `on` key"
    YAML 1.1 reads a bare `on:` as the boolean `true`. Akad recognises this and treats it as `on`, so both `on: [facility_id]` and `"on": [facility_id]` work.

The guard of RI-34 spells out the empty flag. `not ccris_rr_flag` alone is NULL when the flag is empty, and a NULL guard selects nothing, so a facility with a qualifying event and no flag at all would be skipped.

*Worked example (`exists`).* Facility F7 has `rr_flag` true in 2024-05 but `restructuring` has no event for F7 dated up to 2024-05-31. The rule fails for `{facility_id: F7, period: 2024-05}`. *(`not_exists`)*: F9 is in stage 2 without the CCRIS flag, and `restructuring` holds a qualifying event for F9 in that month. Failing.

### `lookup`

For each selected left row, compute measures from matching rows of other datasets, then assert `expect` on the row. Each lookup has a `name`, a `dataset`, the `on` keys, an optional `where` and `match_where`, and `measures`.

```yaml
  - name: RI-36
    description: Days past due equal the age of the oldest unpaid instalment, unless a moratorium is on record.
    kind: lookup
    left: {dataset: snapshot}
    lookups:
      - name: u
        dataset: repayment
        on: [facility_id]
        match_where: >-
          right.due_date <= period_end(left.period)
          and (isnull(right.paid_date) or right.paid_date > period_end(left.period)
               or right.amount_paid < right.amount_due)
        measures: {oldest_due: {min: due_date}}
      - name: mor
        dataset: restructuring
        on: [facility_id]
        match_where: "notnull(right.moratorium_start)"
        measures: {n: {count: event_id}}
    expect: "mor.n > 0 or dpd == coalesce(days_between(u.oldest_due, period_end(period)), 0)"
```

*Worked example.* Facility F3 in 2024-06 has `dpd` 45. Its oldest unpaid instalment fell due on 2024-05-15, and `days_between(2024-05-15, 2024-06-30)` is 46. No moratorium, so `mor.n` is 0 and the rule fails for F3.

**Lookups are independent.** One lookup cannot use the result of another. A rule that needs a chained lookup (the moratorium days between the oldest due date and the month end, for instance) cannot be written. A lookup measure that finds no rows is 0 for `sum` and `count`, NULL for `min` and `max`.

### `by` and `on`, one-sided keys and `missing`

- `by` (`equal`, `compare`) lists **grouping columns**: each side is totalled per `by` value, then the sides are compared. They must exist on both sides.
- `on` (`exists`, `not_exists`, lookups) lists **matching columns**: a left row and a right row match when all of them are equal.

The `by` keys of `equal` and `compare` are all keys present on **either** side. A side with no rows for a key counts as 0 for `sum` and `count` and as NULL for `min` and `max`. So a month with no stage 3 facilities and a ledger value of 0.00 is not a violation, but a truncated extract still is (its total is lower). Set `missing: violation` to flag every key that is absent on one side as well. The default is `missing: zero`.

## Temporal rules

Rules over the months of one entity. The previous month is **found by key**: the row of the same entity whose month is exactly one earlier. It is never "the previous row", so a missing month is not bridged.

### `continuity`

An entity whose row in month t-1 satisfies `when_previous` must have a row in month t.

```yaml
temporal_rules:
  - name: RI-38
    description: A live facility in one month has a row in the next.
    kind: continuity
    dataset: snapshot
    when_previous: "outstanding_balance > 0 and status == 'active'"
```

*Worked example.* F5 is active with a balance in 2024-03, but has no row in 2024-04. The rule reports `{facility_id: F5, period: 2024-04}`, the month that is missing. A facility that ends should say so in its last row (`status: derecognised`), then stop.

Two blind spots: the month after the last month of the batch is never checked, and an entity that is absent from the whole batch, or whose previous row lies before the first month, is not seen.

### `compare_previous`

`expect` over the current row (`cur.`) and the row of the same key one month earlier (`prev.`). `key` picks the entity key (default: `periods.keys` of the dataset). `current` and `previous` filter the two rows.

```yaml
  - name: RI-39
    description: The opening balance of a stage equals its closing balance a month earlier.
    kind: compare_previous
    dataset: movement
    key: [stage]
    current:  {where: "line == 'opening'"}
    previous: {where: "line == 'closing'"}
    expect: "cur.amount == prev.amount"
```

*Worked example.* Stage 2 closes 2024-01 at 5,000, and opens 2024-02 at 4,900. Reported: `{stage: 2, period: 2024-02}`. If stage 2 has no row at all for 2024-01, the rule is **not checked** for 2024-02, since there is nothing to compare with. A first month, or a gap, is `continuity`'s business. If the filter leaves two rows for the same key and month, the rule reports `ERROR`: narrow `key` or `previous.where`.

### `max_run`

`cond` may hold for at most `max` consecutive months. Every month beyond the limit is reported.

```yaml
  - name: RI-45
    description: A moratorium lasts at most six months in a row.
    kind: max_run
    dataset: snapshot
    cond: "moratorium_flag"
    max: 6
```

*Worked example.* F2 has `moratorium_flag` true from 2024-01 to 2024-08. Months 2024-07 and 2024-08 are the 7th and 8th in a row: both are reported. A missing month, or a month where `cond` is NULL, ends a run. Runs are counted inside the batch only (see [Limits](#limits)).

## Transition rules

A **state column** (a flag, a stage, a status) changes from `from` to `to` between month t-1 and month t. Akad matches the two rows by key and checks the change. The dataset needs `periods.keys`. Use `cur.` and `prev.` for the two rows.

A change is selected when `state` was `from` last month and is `to` this month, `when` is true, and `when_exists` (if given) finds a partner row. Then one or more of these must hold:

- `forbid: true`: the change is never allowed.
- `requires`: this expression must be true on the later row.
- `requires_run`: `cond` must have held for at least `min` consecutive months, ending in the month of the change.

### `forbid`, with `when_exists`

```yaml
transition_rules:
  - name: RI-41
    description: An impaired facility that is restructured in the month stays impaired.
    dataset: snapshot
    state: impaired_flag
    from: true
    to: false
    when_exists:
      dataset: restructuring
      on: [facility_id]
      match_where: "period_of(right.event_date) == left.period"   # left = the later row
    forbid: true
```

*Worked example.* F4 is impaired in 2024-02, not impaired in 2024-03, and `restructuring` has an event for F4 dated 2024-03-12. The change is forbidden. Reported: `{facility_id: F4, period: 2024-03}`.

### `requires` and `requires_run`

```yaml
  - name: RI-42
    description: A restructured facility leaves impairment only after six months of full repayment on revised terms.
    dataset: snapshot
    state: impaired_flag
    from: true
    to: false
    when: "rr_flag"
    requires_run: {cond: "period_paid_in_full and on_revised_terms", min: 6}
```

*Worked example.* F6 leaves impairment in 2024-09. `cond` held in 2024-05, 06, 07, 08 and 09, and was false in 2024-04. The run ending in 2024-09 is 5 months, less than 6, so F6 is reported for 2024-09. A missing month or a NULL `cond` ends the run.

**Which months can be checked.** A run of `min` months ending in month t can only be seen if t is at least `min - 1` months after the first month of the batch. Changes in earlier months are not checked. With a batch from 2024-01 and `min: 6`, the first month checked is 2024-06. Use a batch that starts early enough.

A rule may use `requires` and `requires_run` together: both must hold. `forbid` is for changes that are never allowed.

### `allowed_transitions`

Instead of `from` and `to`, list every permitted change as `[from, to]` pairs. Any other change of the state column is a violation. An empty list makes the column immutable. `when` and `when_exists` still narrow which rows are checked. It cannot be combined with `from`, `to`, `forbid`, `requires` or `requires_run`.

```yaml
  - name: stage_moves
    dataset: snapshot
    state: stage
    allowed_transitions: [[1, 2], [2, 1], [2, 3], [3, 2]]     # 1 -> 3 and 3 -> 1 are not allowed
```

## Fields every rule accepts

Every rule in the five sections, and every entry of `business_rules`, accepts these.

| Field | Meaning |
|---|---|
| `name` | Required, and unique across all rule sections. |
| `description` | Free text. |
| `source` | The clause the rule enforces: one mapping or a list. See below. |
| `severity` | `hard` (default) or `soft`. |
| `override_column` | A boolean column. Rows where it is true are skipped. Needs `severity: soft`. |
| `effective_from`, `effective_to` | The dates between which the rule is in force. |
| `tolerance` | `round` and `abs` for the comparisons of the rule. |

### `source`

```yaml
source:
  doc: bnm2022financialreporting      # required
  ref: "BNM/RH/PD 032-13"
  clause: FR22-S10.6(a)
  status: VERIFIED                    # required
  version_date: 2022-06-01            # optional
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

A `soft` rule is a rebuttable presumption: an analyst may override it row by row. Rows where `override_column` is true are not checked. Only a true value overrides: a NULL counts as **not** overridden. `override_column` is accepted by every rule except the `equal` and `compare` kinds of reconciliation, whose results are totals, not rows. In an `aggregate` rule the flagged rows are left out before the measures are computed. The column must exist in the rule's dataset. `severity` itself does not change how a failure is reported.

```yaml
business_rules:
  - name: RI-11
    expression: "not (dpd > 30) or stage >= 2"
    severity: soft
    override_column: sicr_override_flag      # an analyst's reason to keep a facility in stage 1
```

### `effective_from` and `effective_to`

A rule applies to month t if `effective_from` is not after the **last** day of t and `effective_to` is not before the **first** day of t. The test is exact for the whole month. A rule effective from 2024-12-05 applies to December 2024 and later.

Months outside that window are not checked. For a rule on a dataset without the period column, the dates have no effect. For a `business_rules` entry the dates need the `periods` section and its column, or the rule reports `ERROR`.

### `tolerance`

```yaml
tolerance: {abs: 0.01, round: 2}
```

- `round`: both sides of each comparison are rounded to this many decimal places first.
- `abs`: the largest difference that still counts as equal. It also gives `<=` and `>=` that much slack. `<` and `>` get none.

It applies to **every comparison of numbers in the rule's assertion** (`expect`, `requires`). A comparison of text, truth values or dates is left as written, so `segment == 'retail' or ecl <= cap` rounds only the second comparison. It does not apply to guards and not to `in`; in a guard, write `round(x, n)`. Rules without an assertion (`unique`, `exists`, `not_exists`, `continuity`, `max_run`, `forbid`) ignore it, and so do `business_rules`.

## Results

Each rule gives one clause result, as before, plus these fields:

| Field | Meaning |
|---|---|
| `rule_id` | The rule's `name`. |
| `source` | The rule's source clause(s), as a list. |
| `violating_keys` | The keys that break the rule. |

`violating_keys` is **sorted** and capped at `--max-keys` (default 20; `0` = all). The count in `observed` ("37 violating key(s)") is always the full count. Fields appear only when set, so results of older contracts are unchanged.

A rule that cannot run, because of a missing column, dataset, period or DuckDB, gives `ERROR`, with the reason in `message`. An `ERROR` never counts as a pass, and the run as a whole is `ERROR` (exit code 2) if nothing else failed.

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
  "clause_target": "RI-41",
  "status": "FAIL",
  "expected": "impaired_flag True -> False: never",
  "observed": "1 violating key(s)",
  "message": "Rule \"RI-41\" violated by 1 key(s) [FR22-S10.7]",
  "rule_id": "RI-41",
  "source": [{"doc": "bnm2022financialreporting", "ref": "BNM/RH/PD 032-13", "clause": "FR22-S10.7", "status": "VERIFIED"}],
  "violating_keys": [{"facility_id": "F4", "period": "2024-03"}]
}
```

## `akad trace`

`akad trace` lists which clause each rule enforces, with one line per clause and rule. A rule without a source is listed as `NO-SOURCE`, so gaps are visible. It needs no data.

```bash
akad trace -c contracts/example_financing_book.yaml            # CSV on stdout
akad trace -c contracts/example_financing_book.yaml -f md -o trace.md
```

```text
clause,doc,ref,status,rule,rule_type,severity,effective_from,effective_to
CR19-App1-2(d),bnm2019creditrisk,BNM/RH/PD 029-22,VERIFIED,RI-33,reconciliation,hard,,
FR22-S10.5,bnm2022financialreporting,BNM/RH/PD 032-13,VERIFIED,RI-27,aggregate,hard,,
FR22-S10.6(a),bnm2022financialreporting,BNM/RH/PD 032-13,VERIFIED,RI-05,business,hard,,
MFRS9-5.5.11,ifrs2014ifrs9,MFRS 9,SECONDARY,RI-11,business,soft,,
,,,NO-SOURCE,RI-24,aggregate,hard,,
```

## Limits

- **Months only.** The grain is a calendar month. No weeks, days or quarters.
- **A run that began before the batch is under-counted.** `max_run` and `requires_run` count months inside the batch. A moratorium that started in the month before the batch looks one month shorter.
- **No chained lookups.** A lookup cannot use another lookup's result.
- **No average.** Measures are `sum`, `count`, `min` and `max`.
- **Datasets are read fully into memory.** A pandas frame per dataset, so size your machine to your largest month range.
- **`business_rules` keep the behaviour of release 2.0.** They run on pandas: no rounding, no calendar-month arithmetic, and their own reading of NULL. `row_rules` state the same kind of rule without these limits.
- **The primary dataset is always `snapshot`.** A further dataset cannot use that alias; passing one under it is refused with an error.
