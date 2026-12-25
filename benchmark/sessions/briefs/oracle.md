# Brief: write a reference oracle in plain pandas

## Goal
Write `C:\AI\MSC\bench\heldout\oracle.py`: a program that, for one batch, returns the violating keys of each
of 23 data rules. It is the referee of an experiment, so correctness against the written specification is all
that matters. Prefer simple, readable code over speed.

## Read these three files, and only these
- C:\AI\MSC\bench\heldout\spec\schema.yaml
- C:\AI\MSC\bench\heldout\spec\semantics.md
- C:\AI\MSC\bench\heldout\spec\rules.yaml

Do NOT open anything else under C:\AI\MSC. In particular not: heldout\data.py, heldout\examples.py, any folder
`tools`, `akadbench`, `sessions`, `Akad`, `report`. Another person writes the data generator from the same text;
the two must stay independent. Do not search the web.

## Interface
    violations(batch: dict[str, pandas.DataFrame]) -> dict[str, pandas.DataFrame]

- `batch` maps each table name of schema.yaml to a DataFrame. DATE columns (types date and month) are
  datetime64[ns]; NULL is NaT / None / NaN. String columns are object or str dtype.
- The result has one entry per rule id (RI-51 .. RI-73): a DataFrame with exactly the rule's `key` columns, one
  row per DISTINCT violating key, sorted, index reset. Empty frame if the rule holds.
- Also provide `violated(batch) -> dict[str, int]`: rule id -> number of violating keys, only for rules with
  at least one violation.
- One function per rule, named `ri_51` .. `ri_73`, each with a one-line docstring that repeats the rule.

## Points that are easy to get wrong
- S4: guard NULL -> not checked; guard true and assertion NULL -> violation.
- Joins are on ALL key columns of an instrument (agent_id, contract_id, instrument_id) plus period where the rule
  says "same period". `instrument_id` alone is not unique.
- Never let NaN/NaT comparisons or NaN join keys decide a verdict by accident: treat NULLs explicitly.
- Previous month means the calendar month before (use pd.DateOffset(months=1)), found by key, not the previous row.
- A faulty batch may contain duplicate rows, missing rows, NULLs in non-nullable columns and values outside the
  listed ones. The oracle must not crash. With duplicate rows, a key is violated if any of its rows (or row pairs)
  violates the rule.
- Money: round both sides to 2 decimals before comparing.

## Test it
Write a few tiny hand-made frames of your own in a scratch file
oracle_try.py in a scratch folder (not in the project) and check every
rule at least once on a violating and a non-violating case, including the boundary value and the NULL case. Run Python with
C:\AI\MSC\bench\.venv312\Scripts\python.exe.

## Return
Under 200 words: which statements of the specification were ambiguous to you and how you read them (rule id and
one line each); anything you could not do. No code in the reply.
