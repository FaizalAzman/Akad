# Pandera 0.36.0 notes

Scope: the 35 headline rules. The 11 non-headline rules (RI-02, 03, 13, 15, 22, 23, 24, 35, 40, 43, 46)
are not implemented and are left out of the adapter output.

## How the adapter works
Each rule module gives `TABLE` and either `SCHEMA` or `schema(batch)`. The adapter validates
`batch[TABLE]` with `lazy=True`. PASS = no exception, FAIL = `SchemaErrors`, ERROR = anything else.
`runtime_s` covers `batchio.read` plus all 35 validations (imports excluded).

## How n is obtained
Pandera reports row indices in `failure_cases["index"]`. Every check returns a boolean Series aligned to
the rows of the validated table, so n = number of distinct key tuples (the `key` columns of rules.yaml)
among the failing rows. Group rules (RI-25, 26, 27, 28-32, 39) mark every row of a violating period or
(period, stage) false, so distinct keys count periods or (period, stage) pairs. RI-38 marks the row of
month t-1 that has no successor, so n counts missing (facility, month) pairs but the key printed would be
t-1, not t. A scalar check (see S6 below) has no row index; it counts as 1 per failing check.

## Semantics items the tool could not follow at a lower level
- Conditional rules (A => B). Pandera has no built-in conditional check. Only RI-01 and RI-04 are E0;
  every implication needs a lambda (E1).
- S4 NULLs. Column-level `Check` ignores NULLs by default, so every conditional rule is written as a
  dataframe-level lambda that builds the violation mask itself: `A.eq(True) & ~B.eq(True)`. A NULL guard
  is not true (row not checked); a NULL consequent is a violation. For `not X` guards (RI-10) the
  guard is `X.eq(False)`, so a NULL X is not checked. Bool columns with NULL arrive as object dtype and
  int columns with NULL as float; `eq(True)`, `>`, `isin` handle both without crashing.
- S6 one-sided keys. A check can only return a Series aligned to the validated table, so a key that exists
  only on the other side (a gl period with no snapshot rows; a snapshot (period, stage) with no movement
  row) cannot be attributed to a row. RI-28, 29, 30, 31, 32 therefore carry a second check returning one
  scalar bool for those keys (E2 anyway). No scalar is needed for RI-27 (gl only) or RI-25/26/39.
- S7 rounding. Python/numpy rounding is half-to-even. Every comparison uses integer cents computed as
  `sign(x) * floor(abs(x) * 100 + 0.5 + 1e-6)` (half away from zero; the 1e-6 absorbs binary
  representation error such as 1.005 * 100 = 100.49999999999999). The expression is repeated inline in
  each rule because sharing it would be a helper (named code unit). Sums are rounded after summation;
  each side is rounded separately.
- S8 previous month. Matched by key, never by row order: a string key `facility_id|month_index`
  (month_index = year*12 + month), with `isin` against the set of keys satisfying the condition at t-d.
- S9/S10 runs. RUN(c) >= k is tested as "c true in each of months t-k+1 .. t, found by key"; a missing month
  or a NULL breaks it automatically. Evaluable months: `month_index >= min(month_index) + k - 1`, where the
  minimum is over the snapshot of the batch.
- S15 effective_from (RI-44) is `period + MonthEnd(0) >= 2024-12-05` written into the lambda.
- RI-36/37 need the oldest unpaid instalment per (facility, month): a merge of the snapshot keys with
  repayment inside a named check (E2). Memory is about rows x instalments per facility (a few million).

## Readings and ambiguities
- Aggregates skip NULL amounts (SQL/pandas sum), a missing account or line counts 0 (S5). A NULL inside
  money columns of movement/gl is therefore not itself a violation; spec is silent.
- RI-10: read literally as "violated by a non-POCI row that is impaired with stage <> 3, or not impaired with
  stage = 3". A NULL stage or NULL impaired_flag therefore is not a violation (the other reading, B NULL =>
  violation, would flag it).
- RI-21: "floor_excluded is true exactly when class in (...)"; a NULL floor_excluded counts as not true.
- RI-34: the "small retail increase" exemption is evaluated per row because it depends on the row's segment:
  an event qualifies for a retail or NULL-segment row only if retail_rate_increase_rm >= 50; for another
  segment any event with moratorium_only and akpk_flag both false qualifies.
- RI-36/37: a facility with more than one moratorium event uses the first one (the spec says at most one).
- RI-38: "t-1 and t both in the batch" is read as month t being a month present in the snapshot.
- No error or contradiction found in the spec or the examples.
