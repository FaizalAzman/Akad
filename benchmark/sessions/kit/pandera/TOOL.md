# Your tool: Pandera (0.36.0, pandas backend)

Run the commands of the guide like this:

    {PYTHON} {SANDBOX}/check.py run        (or: draft | gate | gate --only RI-xx,RI-yy | final)

Installed source: `{SITE}/pandera`.

- The adapter reads a batch into a dict of pandas frames, one per table (DATE columns are `datetime64[ns]`,
  NULL is NaN/NaT/None), and calls `schema.validate(frame, lazy=True)`.
- `pandera/rules/RI_xx.py`: one module per rule, with `TABLE` (the table that is validated) and either
  `SCHEMA` (a `DataFrameSchema`) or, only if the rule needs another table, a function `schema(batch)` that
  returns a `DataFrameSchema` whose check closes over the other frames of `batch`.
- `pandera/pattern/RI_00.py` shows the layout.

Levels: a schema of built-in checks (`Column`, `Check.isin`, `Check.ge`, `nullable`, `unique`, ...) is E0, a
check with a Python lambda over the validated frame is E1, a function (also `def schema(batch)`) is E2.
