# Contract YAML Reference

!!! warning "Unknown keys are ignored, with a warning"
    A key Akad doesn't recognise, usually a typo such as `freshnes:` or `max_null_percentag:`, is ignored, so the rule it was meant to declare is **not enforced**. Akad warns whenever a contract with unknown keys is loaded, and `akad check --strict` fails on them. Run it in CI. Unknown keys will become an error in the next major version.

```yaml
apiVersion: datacontract/v1
kind: DataContract

metadata:
  name: daily_sales          # unique identifier
  version: "1.0.0"           # semantic version
  owner:
    team: Data Engineering
    email: data@example.com
  tags: [finance, daily]

dataset:
  format: parquet             # parquet | sql
  location: /data/sales/daily.parquet

  # SQL datasets:
  # format: sql
  # connection_string: postgresql://user:pass@host:5432/db
  # table_name: daily_sales

on_breach: warn               # warn | fail

schema:
  enforce_no_extra_columns: false
  columns:
    - name: sale_id
      type: string            # string | integer | float | boolean | date | timestamp
      nullable: false
      allowed_values: [SALE, REFUND]

freshness:
  max_age_hours: 25
  check_column: sale_date     # optional — uses max(column) instead of file mtime

volume:
  min_rows: 1000
  max_rows: 10000000

quality:
  - column: sale_id
    max_null_percentage: 0.0
    max_duplicate_percentage: 0.0
  - column: amount
    min_value: 0.01
    max_value: 9999999.0

business_rules:
  - name: ship_date_required_when_completed
    expression: "status != 'COMPLETED' or ship_date.notnull()"
    description: "Completed orders must have a ship date"   # optional
  - name: end_after_start
    expression: "end_date >= start_date"
    key: [order_id]                    # optional: list the violating rows by order_id
```

A business rule reports how many rows break it. Add `key` (one or more columns that identify a row) and the failed clause also lists the violating rows, as `violating_keys`:

```json
{"clause_type": "business_rule", "clause_target": "end_after_start", "status": "FAIL",
 "observed": "2 violating row(s)", "violating_keys": [{"order_id": "O-1042"}, {"order_id": "O-1077"}]}
```

The keys are distinct, sorted and capped at 20 per rule (`max_keys=` on `DataContractValidator`, 0 for all). Redaction masks them like any violating key. If a key column is missing, the rule reports `ERROR`. A rule without `key` reports a count only, as before.

## Rules across rows, tables and months

These keys are optional. A contract without them works as before. Details, examples and limits are on [Rules across rows, tables and months](rule-types.md).

| Key | Purpose |
|---|---|
| `datasets` | Further datasets by alias (`gl`, `repayment`, ...), for rules that relate tables. The primary `dataset` is `snapshot`. |
| `periods` | The reporting-month column, and the entity key of each dataset. Needed by temporal and transition rules. |
| `row_rules` | A condition on every row, or on the rows a filter selects: `where` + `expect`. Reads NULL like the other sections and can round. |
| `aggregate_rules` | Totals, counts and uniqueness over groups of rows. |
| `reconciliation_rules` | Totals or rows compared across datasets: `equal`, `compare`, `exists`, `not_exists`, `lookup`. |
| `temporal_rules` | Rules over the months of one entity: `continuity`, `compare_previous`, `max_run`. |
| `transition_rules` | Allowed and forbidden changes of a state column between months. |

`business_rules` entries also accept `source` (the clause the rule enforces), `severity` (`hard` or `soft`), `override_column` (soft rules only), `effective_from` and `effective_to`. Every rule in the sections above accepts the same fields, plus `tolerance`.

```yaml
reconciliation_rules:
  - name: balance_matches_ledger
    kind: equal
    left:  {dataset: snapshot, measure: {sum: outstanding_balance}}
    right: {dataset: gl, where: "account == 'GROSS_FINANCING'", measure: {sum: amount}}
    by: [period]
```

Install DuckDB for these sections: `pip install "akad-framework[rules]"`. See also the full [example contract](https://github.com/FaizalAzman/Akad/blob/main/contracts/example_financing_book.yaml).
