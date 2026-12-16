# Akad rule set: notes of the author session

All 46 rules are named entries of one contract, `contracts/book.yaml` (primary dataset `snapshot`,
the other five tables as `datasets`). No schema, quality, freshness or volume section is declared
(none is required by the contract format), so every clause in a result belongs to a rule. No custom
validator is needed, `mapping.yaml` is empty. The adapter passes the months as
`min..max` over the periods of snapshot, gl and movement, and `max_keys=0` (all keys). `n` is read
from the clause `observed` text ("N violating key(s)", the full count).

Provenance: `source` is a list with one entry per clause (doc, clause, status) as in rules.yaml.
The eight INFERRED rules (RI-02, 03, 22, 23, 24, 35, 40, 46) have no document, and `source.doc` is
mandatory in Akad, so they carry no `source` (`akad trace` lists them as NO-SOURCE).

## Semantics items and how they were followed

- S4: `where` is a guard (NULL = not selected), `expect` an assertion (NULL = violation). Row rules
  and the other new sections follow this natively. `business_rules` were not used (pandas NULL reading).
- S7: `tolerance: {round: 2}` on every rule that compares money; it rounds both sides of each numeric
  comparison. Where the rounding is needed in a guard (RI-15, and the unpaid test of RI-36/37)
  `round(x, 2)` is written in the expression.
- S9/S10: `max_run`, `requires_run` follow S9/S10 exactly (first evaluable month = first batch month
  + min - 1), provided the batch months are given explicitly (the adapter does).
- S12: the condition of an event is part of the search (right `where` + `match_where`).
- S14: unpaid = paid_date NULL, or after month end, or round(amount_paid) < round(amount_due).
  A NULL amount_paid with a paid_date present is "not unpaid" (comparison is NULL, guard false).
- S15: soft rules via `severity: soft` + `override_column`; RI-44 via `effective_from: 2024-12-05`.
- RI-10, RI-21 ("true exactly when"): both sides wrapped in `coalesce(.., False)`, so a NULL flag or
  NULL counterparty_class counts as "not true" (S4) and does not by itself raise an alarm.
- RI-14: `where stage in (1,2,3)`, one expression for the two branches.
- RI-37: the moratorium days after d0 are computed in one `expect` expression from two independent
  lookups (u: oldest unpaid due date; mor: moratorium start and end as min over the events that have a
  moratorium_start). Number of days in (d0, L] and [start, end] = max(0, min(L' - d0, L' - start + 1))
  with L' = min(end, last day of t). This relies on "a facility has at most one event with a moratorium".
  The doc says a chained lookup is not possible; the formula needs none.
- RI-46: written as `allowed_transitions: []` (an immutable state column) instead of `compare_previous`,
  because `compare_previous` raises ERROR on duplicate keys (see findings).

## Known deviations (NULLs in state columns, duplicates)

- RI-41/42/43/44 select a change `from: X` `to: Y`; Akad does not allow `to` to be NULL, so a row whose
  state at t is NULL is not selected. For RI-42/43/44 that equals S4 ("not impaired_flag" is not true
  for NULL). For RI-41 the consequent "impaired_flag at t" being NULL would be a violation under S4,
  but Akad does not report it.
- RI-39, RI-40: with duplicate rows for one key and month (e.g. after the RI-24 fault), `compare_previous`
  returns ERROR for the rule (documented behaviour), so these two rules alarm as ERROR on such batches.

## Engine findings

1. `compare_previous` ERROR on duplicate keys. Contract: RI-40 as in book.yaml. Data: snapshot with a
   second row for (A, 2024-06) (example EX-RI24-1). Expected (semantics.md S8): the previous month is
   found by key; for a duplicated key the rule has no defined single "previous row", and a key
   violation is already RI-24's job. Actual: `Rule "RI-40" could not be evaluated: 1 key(s) of
   'snapshot' have more than one previous row; narrow key or previous.where`. This is documented in
   rule-types.md (compare_previous), so the rule stays E0, but the verdict on such batches is ERROR.
   Workaround used only for RI-46 (transition rule, no such check).
2. No way to select a NULL state in a transition rule: `to` is `bool | int | str | None` but `None` means
   "not given" and the model rejects it ("needs from and to"). Not documented; affects RI-41 only (above).
3. `ref` in `source` is optional, but `doc` is mandatory, so a rule without document (INFERRED) cannot
   declare `status: INFERRED` through `source`. The docs list INFERRED as a status; the example
   contract leaves such a rule without a source.
4. `akad trace` writes one line per clause with the rule's own doc; because rules.yaml gives one doc per
   rule while some clauses belong to another document (e.g. RI-10 clause MFRS9-5.5.3 under
   bnm2022financialreporting), the trace repeats the catalogue's doc for each clause (as given in spec).
5. No other documented feature failed. `add_months` clamps month ends correctly (RI-19 examples).
   Parquet booleans with NULLs arrive as pandas `object`; the adapter converts them to the nullable
   `boolean` dtype before registering them (set-up, no rule logic).

## Spec ambiguities

- RI-10/RI-21: NULL flags (see above). The catalogue does not say whether "X is true exactly when Y"
  with X NULL is a violation.
- RI-37 with several events that have a moratorium (the schema says at most one): min of start/end
  over the events would mix them.
- RI-31 `doc`: clause CR19-S8.4 is listed under bnm2022financialreporting although its id belongs to the
  2019 credit-risk document; copied as given.

## Timing

One gate book (about 112,000 snapshot rows, 198,000 repayment rows): about 0.7 s for reading and
validating all 46 rules (DuckDB). The 162-batch gate takes about 40 s including process start.
