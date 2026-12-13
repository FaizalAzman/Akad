# Akad 2.1.0 notes

All 46 rules are declared in three contracts (one per primary table, because
`business_rules` and the rule-set alias `snapshot` always refer to the primary
dataset of a contract):

- `contracts/snapshot.yaml`: primary = snapshot; facility, repayment,
  restructuring, gl, movement are passed as extra datasets.
- `contracts/restructuring.yaml`: primary = restructuring (alias `snapshot`
  inside the contract): RI-16..RI-20.
- `contracts/facility.yaml`: primary = facility (alias `snapshot`): RI-22.

No custom validator is needed (no `validators/` files). RI-04 is stated by the
schema (`nullable: false`), see `mapping.yaml`; it cannot carry a `source`
(schema columns have none), so it is absent from `trace.*`.

`trace.md` / `trace.csv` are the output of `akad trace` (same code, `akad.trace`)
for the three contracts merged. `akad check --strict` passes on all three.

## How the rules are written

- Rules with a guard and a consequent ("A => B") on one table are
  `reconciliation_rules` of kind `lookup` with a *self lookup* (the table joined
  to itself on its key, measure `count(*)`, never used). `left.where` is the
  guard A (NULL = not selected, S4) and `expect` is B (NULL = violation, S4).
  This is the only way found to get both S4 halves right on boolean columns that
  can hold NULL, see Engine findings 1-2. It also gives the key count
  (`n` = distinct violating keys) and Akad's own rounding (`tolerance`).
- RI-01 and RI-03 are plain `business_rules`: they involve only numeric columns,
  where pandas gives the S4 answer (NaN comparison is false = violation).
- Soft rules RI-11 / RI-12: `severity: soft` + `override_column` (S15).
  RI-44: `effective_from: 2024-12-05`.
- Aggregates over gl / movement: `aggregate_rules` (RI-24 `unique`, RI-25..27).
- Reconciliations: `equal` (RI-28, 30, 32), `compare` (RI-29, 31), `exists`
  (RI-33, 35), `not_exists` (RI-34), `lookup` (RI-36, 37).
- Temporal: `continuity` (RI-38), `compare_previous` (RI-39, 40, 46), `max_run` (RI-45).
- Transition: RI-41 (`allowed_transitions` + `when_exists`), RI-42..44
  (`requires_run`, RI-43 also `requires`).
- `source`: one entry per clause of rules.yaml (doc, clause, status). INFERRED
  rules have no document in rules.yaml but Akad requires `doc`, so they carry the
  placeholder `doc: none`. `ref` is left out (rules.yaml has none).

## Semantics items

- S4: followed everywhere by the SQL rule types (guard NULL = not selected,
  assertion NULL = violation). Two places needed care:
  - RI-34: the guard "not ccris_rr_flag" is written `isnull(ccris_rr_flag) or not
    ccris_rr_flag` (a NULL flag on a qualifying row is a violation: A true, B NULL).
    The Akad example contract writes `not ccris_rr_flag`, which skips such rows.
  - RI-41: `from: true / to: false` would not flag `impaired_flag` NULL at t (the
    `to` test is `IS NOT DISTINCT FROM false`). Written as `when: prev.impaired_flag`
    + `allowed_transitions: [[true, true]]`, which flags false and NULL.
  - RI-15: the guard "allowance = 0 after rounding" cannot round, so the rounding
    comparison is placed in `expect` (`isnull(allowance) or allowance != 0 or
    notnull(pool)`, tolerance round 2): equivalent, including A = NULL.
- S7 (rounding): `tolerance: {abs: 0.0, round: 2}` on every money comparison in an
  assertion (SQL `ROUND`). Guards cannot round. The only money comparison in a
  guard is the unpaid test of RI-36/37, `amount_paid < amount_due`; it is written
  `amount_paid < amount_due - 0.005`, which equals "round(paid) < round(due)" when
  `amount_due` is a 2-decimal amount (it is, by schema). Not exactly equal for an
  `amount_due` with more than 2 decimals. Also, DuckDB `ROUND` on DOUBLE is used as
  is; exact half-cent ties on binary floats may differ from decimal half-away.
- S8/S9/S10: engine behaviour matches (previous month by key, run islands, first
  evaluable month `min - 1` months after the first batch month).
- S6: `equal`/`compare` use the union of keys with 0 for a missing side.
- S12: `exists`/`not_exists` test `match_where` inside the search.
- RI-19: Akad has no add-months function. Written with `period_of`, `days_between`,
  `days_in_period` only: the month distance between application and end month is
  read from the day distance between the two month starts (5 months <= 153 days,
  6 months = 181..184, 7 months >= 212), then the day of month is compared. It is
  exact for every date (checked on 20 000 random dates around the limit against a
  reference implementation: same violation count).
- RI-37: a lookup cannot use another lookup's result, but the two lookups give the
  scalars (oldest due date d0, moratorium start/end), and the overlap
  `max(0, min(end, L) - max(start, d0 + 1) + 1)` is written as a case split in
  `expect` (the language has no min/max and no boolean arithmetic). Checked on a
  gate book with 1 369 moratorium rows and a perturbed dpd against a brute-force
  day count: identical violation counts (RI-36 45 191, RI-37 624). Undefined case:
  moratorium_end NULL with moratorium_start not NULL gives a violation.
- RI-21: `coalesce(counterparty_class in (...), False)`: a NULL class is "not one of".

## Adapter

- Reads the six files with pyarrow/pandas, DATE columns to `datetime64[ns]`.
- `validate_dataframe(primary, contract, datasets=others, periods="first..last",
  max_keys=0)` per contract; `periods` = all months of snapshot, gl, movement.
  For restructuring/facility contracts the other tables are passed but not the key
  `snapshot` (see finding 4).
- Result clause -> rule through `rule_id` / `clause_target` (name `RI-xx`), or
  through `mapping.yaml` ("clause_type:clause_target") for RI-04. All other clauses
  (schema type check of rr_flag) are ignored. `n` = first integer of `observed`
  ("N violating key(s)"; business rules say "N violating row(s)", schema "N nulls
  found"). ERROR if any clause of the rule is ERROR. A context-level error
  (clause without target) marks every rule of that contract ERROR.
- One gate-book batch (about 112 000 snapshot rows, 198 000 repayment rows): about
  1 s for read + all 46 rules (whole gate of 162 batches: 57 s).

## Engine findings

1. `business_rules` crash on NULL in a boolean column under `not`. Data:
   `weak = [True, False, None]` (object dtype, what pandas gives for a Parquet bool
   with a NULL), `imp = [False, False, False]`; contract
   `business_rules: [{name: R, expression: "not weak or imp"}]`.
   Expected (S4): row 0 violation, row 1 fine, row 2 (guard NULL) not checked.
   Actual: `business_rule.error`, "bad operand type for unary ~: 'NoneType'" (the
   rule is ERROR for the whole batch). The documented fix would be a different
   dtype, but see 2.
2. `business_rules` drop a NULL assertion. Same rule on `a = [100, 100]`,
   `b = pd.array([False, None], dtype="boolean")`, expression
   `"not (a > 90) or b"`: expected 2 violating rows (A true; B false / NULL);
   actual 1 (the NA row is neither pass nor fail: `(~mask).sum()` skips NA).
   The docs say business rules treat NULL differently from the new sections; the
   effect is that S4 (A true, B NULL = violation) cannot be met on a boolean column
   in `business_rules`, so the snapshot rules go through the SQL rule types.
3. `tolerance` is applied to every comparison of the assertion, including string
   and boolean ones, and `ROUND` of a VARCHAR is a binder error. Contract:
   `kind: lookup ... expect: "k != 'x' or v >= w", tolerance: {round: 2}`, data
   `k = ['x','y']`. Expected: rounding only the numeric comparison (docs: "both
   sides of each comparison"). Actual: ERROR "No function matches round(VARCHAR,
   INTEGER_LITERAL)". Workaround used: string/boolean parts go to `left.where`
   (guards are not rounded) or to a rule without tolerance.
4. `validate_dataframe(df, contract, datasets={"snapshot": other})` silently
   replaces the primary frame (`{PRIMARY_ALIAS: df, **datasets}` in
   `engine._run_context_validators`), although a contract may not declare a
   dataset named `snapshot`. Result: "unknown column ... in 'left'" errors on
   the primary's columns. The adapter therefore does not pass the table called
   `snapshot` to the restructuring/facility contracts.
5. `business_rules` have no rounding: `tolerance` is ignored ("business_rules
   ignore it", docs) and pandas `eval` has `abs`/`floor`/`ceil` but no `round`.
   Money rules therefore use the SQL rule types (this is why RI-02, 15, 18, 22, 23
   are self lookups, not business rules).
6. No `business_rules`/guard support for calendar-month arithmetic (documented
   limit); worked around for RI-19 (see above) with day-count ranges.
7. Documentation: `rule-types.md` says a lookup rule's keys are "the left
   dataset's periods.keys plus its period column". For a non-periodic primary
   (restructuring, facility) with `periods.keys.snapshot` set, only the key is
   reported, as expected; without `periods` the `on` columns are used.
   (Behaves as documented; noted because the primary alias `snapshot` for a table
   that is not a snapshot is confusing.)

## Spec / examples remarks

- rules.yaml gives one `doc` per rule even where a clause belongs to another
  document (e.g. RI-05 lists `CIP15-13.1(i)` under `bnm2022financialreporting`).
  Copied as given.
- INFERRED rules have no `doc`; Akad needs one (placeholder `none`).
- S7 says "half away from zero"; floating-point ties (x.xx5 stored as double) are
  at the mercy of the engine's `ROUND`.
- RI-37 for a moratorium with NULL end and RI-21 / RI-34 with NULL attributes are
  not defined by the spec; readings are listed above.
- No inconsistency found between the examples and rules.yaml; all 160 examples and
  both gate books pass.
