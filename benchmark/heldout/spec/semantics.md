# Semantics of the held-out rules

One reading of the rules, shared by the oracle, the fault injector and every tool.

## The batch

- A batch is 7 consecutive months, the *batch periods* P. Every table has a `period` column.
- A month is stored as the DATE of its first day (`2024-06-01`). The *reference date* of month t is the
  last calendar day of t (`2024-06-30`).
- `accounting` has rows only in the last month of a quarter (March, June, September, December).
- An instrument is identified by the three columns (`agent_id`, `contract_id`, `instrument_id`) together.

## Items

| # | Topic | Rule |
|---|---|---|
| S1 | Row matching | Rows of different tables or months are related only by the keys named in the rule, never by row order. |
| S2 | Batch periods | Every rule is checked for every month t in P. |
| S4 | NULLs | A condition that is NULL is not true. In `A => B`: if A is NULL the row is not checked; if A is true and B is NULL the row is a violation. "x is NULL" and "x is not NULL" are ordinary true/false conditions. |
| S6 | Two tables | "x in table U" for a row of table V means the row of U with the same instrument (or the key named in the rule) and the same period. A rule that *compares* columns of two tables is checked only where both rows exist. A rule that says a row or a role *must exist* is violated when it does not. |
| S7 | Rounding | Money is compared after rounding each side to 2 decimal places. Tolerance is 0. |
| S8 | Previous month | "x at t-1" is the row with the same key and the month before t, found by key. If that row does not exist (first month of the batch, a new entity, or a gap), the rule is not checked for that entity at t. |
| S16 | Alarm | A tool *alarms* on a rule in a batch if it reports at least one violation of that rule, or an error for it. An alarm on a clean batch is a false alarm. |

## What a tool must report

For each rule: whether it is violated in the batch (the alarm), and, where the tool can, the number of
violating keys (`key` in `rules.yaml`). Only the alarm is needed to pass the conformance gate.
