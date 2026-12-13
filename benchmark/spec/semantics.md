# Rule semantics (frozen at F1)

One reading of the catalogue, shared by the oracle, the fault injector and
every tool implementation. Where a tool construct cannot follow an item, the
artefact is scored as it is and the cause is reported.

## The batch

- A batch is 13 consecutive months `[T-12, T]`, the *batch periods* P.
- `snapshot`, `gl` and `movement` contain only rows of those months.
- `facility`, `repayment` and `restructuring` have no period column. They are
  given whole (all facilities, all instalments that have fallen due up to the
  last day of T, all events up to the last day of T) and are reached through
  dates.
- A month is stored as the DATE of its first day (`2024-06-01`).
- `last day of t` is the last calendar day of month t. `month of d` is the
  month that contains date d.

## Items

| # | Topic | Rule |
|---|---|---|
| S1 | Row matching | Rows of different tables or months are related only by the keys and conditions named in the rule (same `facility_id`, previous month, ...), never by row order. |
| S2 | Batch periods | Every rule is checked for every month t in P. |
| S3 | Date-referenced tables | An event or instalment belongs to month t if its date lies in t. |
| S4 | NULLs | A condition that is NULL is not true. In `A => B`: if A is NULL the row is not checked; if A is true and B is NULL the row is a violation. |
| S5 | Empty aggregates | A sum or count over no rows is 0. |
| S6 | One-sided keys | A reconciliation is checked for every key (period, or period and stage) present on either side. A side with no rows for a key contributes 0. So a month with no stage-3 facility and `ECL_S3 = 0.00` is not a violation. |
| S7 | Rounding | Money is compared after rounding each side to 2 decimal places, half away from zero, for `=`, `<=` and `>=`. A computed term (1% of a base) is rounded after it is computed. Tolerance is 0. |
| S8 | Previous month | "x at t-1" is the row with the same key and the month before t, found by key (never by row order). If that row does not exist (first month of the batch, or a gap), the rule is not checked for that entity at t. |
| S9 | Runs | `RUN(c) at t` = the number of consecutive months ending at t (t included) in which c is true for the facility, counted inside the batch. A missing month or a NULL c breaks the run. If c is not true at t, `RUN(c) at t` = 0. |
| S10 | Evaluable months | `RUN(c) at t >= k` can only be judged when k months of history are in the batch: it is checked only for t >= first month of P + (k-1) months. With 13 months, RI-42 and the run part of RI-43 are checked from month 6, RI-44 from month 12. "At most 6 consecutive months" (RI-45) is checked in every month on the run seen inside the batch. |
| S11 | Continuity | RI-38: if a facility's row at t-1 is live, a row at t must exist. A derecognised facility has a row in its derecognition month and none after. Not checkable: a facility missing from the first month of P onward, or from the whole batch. |
| S12 | Existence | "has an event with condition c" means: at least one row of the other table has the same `facility_id` and satisfies c. The condition is part of the search, not a filter applied afterwards. |
| S13 | Movement sign | Outflow lines (`transfer_out`, `derecognised`, `write_off`) are stored negative. |
| S14 | Repayment | One payment event per instalment. An instalment is unpaid at the last day of t if `paid_date` is NULL, or `paid_date` is after the last day of t, or `amount_paid < amount_due`. Only instalments with `due_date` on or before the last day of t count. |
| S15 | Soft rules and effective dates | A soft rule skips rows whose override column is true. A rule with `effective_from` applies to month t only if `effective_from` is on or before the last day of t. |
| S16 | Alarm | A tool *alarms* on a rule in a batch if it reports at least one violation of that rule, or an error for it. An alarm or an error on a clean batch is a false alarm. |

## What a tool must report

For each rule: whether it is violated in the batch (the alarm), and, where the
tool can, the violating keys named in the catalogue (`key`). Only the alarm is
needed to pass the conformance gate.
