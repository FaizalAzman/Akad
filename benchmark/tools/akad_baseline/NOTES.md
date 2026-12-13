# Akad 2.0.0 baseline: notes

Scope: the 35 headline rules. 17 at E0 (business rules in YAML), 18 at E2 (custom validators), 0 at E3.
The non-headline rules are not implemented and are listed as E3 only to mark them out of scope.

## Business-rule language
`business_rules[].expression` is evaluated by `df.eval(expr, engine="python")` once per contract, on the
whole table; the result must be a boolean mask. Usable: comparisons, `and/or/not`, `isin`, `notnull/isnull`,
`.abs()`, `.dt.year/.month/.day`. Not usable: aggregates, other tables, previous row, date offsets
(`pd` is not visible). A rule that evaluates to all True passes; the result carries only the count
("N violating row(s)"), which is read back as `n`.

## Implication form
`A => B` is written `not (A) or (B)` where A is a comparison. A comparison with a NULL (NaN/NaT/None) is False, so
`not (A)` is True and a row with A NULL is not checked (S4). B is written so that NULL gives False:
a comparison, or `col == True` for a boolean column (an object column holding None gives False). So A true
and B NULL is a violation (S4). The form `(dpd <= 90) or ...` would be wrong (NULL dpd would violate).

## Semantics items not followed exactly by E0 constructs
- S7 rounding: `x.abs() < 0.005` stands for "rounds to 0.00" in RI-18 (zero test only; differs from
  half-away only for a value exactly 0.005 in binary floating point). The only E0 money comparison.
- RI-19: no date offset in the language, so "application_date + 6 calendar months, clamped to month end" is
  written as month-index arithmetic: end month < app month + 6, or equal and end.day <= app.day. Exact,
  because a clamped limit and an unclamped one give the same result for any end date in that month.
- RI-10, RI-21: "is true exactly when" reads a NULL flag as "not true" (`flag == True`); NULL stage is
  `stage == 3` False. So impaired NULL with stage 3 violates, NULL with stage 1 does not.
- RI-01: a NULL stage is not in (1, 2, 3) and violates.
- Declared-type constraints (schema, quality, freshness, volume) are not used: the schema `allowed_values`
  compares against strings and cannot test the integer `stage`, and no other clause belongs to a rule.

## E2 validators
Each rule is one class in `validators/RI_xx.py`, constructed with the six tables of the batch (a closure over
other tables is E2). The result clause has `clause_type = "RI_xx"`; the message and `observed` carry the number of
violating keys. Money is held as integer units of 1e-5 per row, summed exactly, then rounded half away from
zero to cents (`validators/_common.py`); the 1% term is taken from the exact integer total, so half-cent ties
follow S7. Previous month and run logic uses month index (year*12+month) and key joins, never row order.
Loops: RI-36/37 iterate over the 13 month ends (not rows).

Readings of the spec:
- Batch months: for RI-38 the last month is the maximum snapshot period; RI-42/44 evaluable-month limits
  use the minimum snapshot period (S10).
- RI-29: "where not floor_excluded" keeps rows with `floor_excluded == False` (a NULL flag is outside the sum).
- RI-30/31/32: keys are the union of both sides (S6); a snapshot stage 4 with ECL gives a RI-30 key with no
  movement row, which is reported as a violation.
- RI-34: the segment test inside the event condition uses the snapshot row's segment (as in EX-RI34-6). A
  NULL `retail_rate_increase_rm` does not qualify for a retail row.
- RI-36/37: a NULL `amount_paid` is not "short" (NULL comparison is not true); a NULL `paid_date` is unpaid.
  At most one moratorium event per facility is used (the first).
- RI-39: a key (period, stage) is checked only if a closing row of the previous month exists; a missing
  opening side counts as 0.
- RI-44: effective date 2024-12-05 is a constant in the validator.

## Adapter
Reads the Parquet files itself (DATE -> datetime64[ns]), validates each table's DataFrame with
`validate_dataframe`, and picks per rule the clauses listed in `mapping.yaml`. Only mapped clauses count.
The contracts contain only business rules (no schema, freshness, volume, quality), so no unrelated clause exists.
An empty table makes Akad's business-rule validator return no clause; the adapter reports PASS for such E0 rules.

## Spec remarks
- The wording of RI-10 ("violated by ... not impaired with stage = 3") leaves NULL impaired_flag open; read as above.
- RI-30 literal S6 reading makes an out-of-domain stage in the snapshot (RI-01 fault) also a RI-30 violation;
  the oracle may or may not do the same.
