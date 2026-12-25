# Your tool: dbt (dbt-core 1.12.8 with dbt-duckdb 1.11.1 and the packages dbt_utils 1.3.0 and dbt_expectations 0.10.10)

Run the commands of the guide like this:

    {PYTHON} {SANDBOX}/check.py run        (or: draft | gate | gate --only RI-xx,RI-yy | final)

Installed source: `{SITE}` (folders `dbt`, `duckdb`); the packages: `dbt/project/dbt_packages/`
(the tests of dbt_expectations are in `dbt_expectations/macros/schema_tests/`; look through all of them before you choose).

- `dbt/project/models/<table>.sql`: one view per table, ready. Do not change them. Refer to them with `ref('<table>')`.
- `dbt/project/models/schema.yml`: built-in, `dbt_utils` and `dbt_expectations` tests of the rules. **Name every test of rule RI-xx
  `RI_xx`** (or `RI_xx_a`, `RI_xx_b` if a rule needs several). Arguments go under `arguments:`; `config: where:` filters rows.
- `dbt/project/tests/RI_xx.sql`: a singular test (a SELECT that returns the violating keys, one row per key).
- `dbt/project/macros/`: your own generic tests, if a rule needs one.

Levels: a built-in, `dbt_utils` or `dbt_expectations` test with scalar expressions is E0, a singular test or a relational
expression is E1, a generic test of your own is E2.

`schema.yml` holds one test as a pattern (`RI_00`). It is not a rule; delete it.
