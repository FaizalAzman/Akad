# Your tool: Great Expectations (GX Core 1.25.0, tables loaded into SQLite)

Run the commands of the guide like this:

    {PYTHON} {SANDBOX}/check.py run        (or: draft | gate | gate --only RI-xx,RI-yy | final)

Installed source: `{SITE}/great_expectations`.

- The adapter loads every table of a batch into one SQLite database (SQLite {SQLITE}): a table asset per table. DATE columns
  are ISO text (`'2024-06-01'`), booleans are 0/1.
- `gx/rules/RI_xx.py`: one module per rule, with `TABLE` (the table asset the expectations run on) and
  `EXPECTATIONS` (a list of Expectation objects). `gx/pattern/RI_00.py` shows the layout.
- `row_condition` with `condition_parser="great_expectations"` (or the `Column` condition objects) filters rows. A custom SQL expectation is
  `gxe.UnexpectedRowsExpectation(unexpected_rows_query="...")`, a SELECT that returns the violating keys, one row per key;
  `{{batch}}` stands for the table of the asset, and other tables can be named directly.

Levels: a built-in expectation with scalar parameters is E0, `UnexpectedRowsExpectation` is E1, an
Expectation class of your own is E2.
