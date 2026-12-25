# Your tool: datacontract-cli (version 1.3.1, checks run on DuckDB)

Run the commands of the guide like this:

    {PYTHON} {SANDBOX}/check.py run        (or: draft | gate | gate --only RI-xx,RI-yy | final)

Installed source: `{SITE}/datacontract` (the checks: `engines/checks/create_checks.py`; the JSON schema of the contract
format: `schemas/`), and the contract model `{SITE}/open_data_contract_standard`.

- The adapter builds one data contract in the Open Data Contract Standard (ODCS 3.1) with every table of a batch as a schema
  object and every column as a property with its type. It adds the checks of your rule files to it and runs `datacontract test`.
- `dcc/rules/RI_xx.yaml`: one file per rule. It is a piece of the contract: a list `schema:` with the table (`name:`), and in it the
  `quality:` list of the table, or `properties:` with the `quality:` or `relationships:` list of a column.
  `dcc/pattern/RI_00.yaml` shows the layout. Do not set `id`; the adapter does it.
- Library checks: `metric: nullValues | missingValues | invalidValues | duplicateValues | rowCount` with `arguments:` and one comparison
  (`mustBe`, `mustBeLessThan`, ...). `relationships:` is a foreign key to a column of another table.
- SQL checks: `type: sql` with `query:` and one comparison. The query returns one number, here the number of violating keys, with
  `mustBe: 0`. `{model}` stands for the table of the entry, and all tables can be named directly. Only SELECT is allowed.
- `dcc/checks/<id>.yaml`: a custom check of your own, if a rule needs one (`type: custom`, `engine: datacontract-cli`,
  `implementation: {check: <id>, arguments: {...}}`; see `engines/checks/custom_quality_check.py`).

Levels: a library check or a relationship is E0, a SQL check is E1, a custom check of your own is E2.
