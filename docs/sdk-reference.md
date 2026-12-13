# Python SDK Reference

## `DataContractValidator`

```python
from akad import DataContractValidator, DataContractBreachError

# Option A — from local YAML file
validator = DataContractValidator(
    contract_path="contracts/sales.yaml",
    extra_validators=[MyValidator()],       # optional plugins
    periods="2023-12..2024-12",             # optional: months to check (default: all present)
    max_keys=20,                            # optional: violating keys per rule (0 = all)
    on_breach="fail",                       # optional override ("warn" | "fail")
    on_error="fail",                        # optional override ("warn" | "fail")
    fail_on_skipped=False,                  # treat SKIPPED clauses as BREACH when True
    strict=False,                           # raise ValueError on unknown contract keys
    on_breach_callback=None,                # optional callable(contract, result)
)

# Option B — from an already-loaded DataContract
validator = DataContractValidator(contract=my_contract)

result = validator.validate()                  # reads from storage
result = validator.validate_dataframe(df)      # gated in-memory pandas DataFrame or PyArrow Table/RecordBatch
```

### Exceptions (`on_breach: fail` only)

| Exception | Raised when |
|---|---|
| `DataContractBreachError` | The dataset was evaluated and violated the contract (`BREACH`) |
| `DataContractEvaluationError` | The contract couldn't be evaluated (`ERROR`): unreadable dataset, erroring rule or validator |
| `DataContractError` | Base class of both; catch it to handle either. `exc.result` holds the full `ValidationResult` |

The exception text names the clauses by type and target, so an orchestrator log (Airflow, Dagster, CI) shows the cause without extra code:

```
DataContractBreachError: Contract "daily_sales_silver" breached. 4 clause(s) failed: schema.allowed_values(currency_code), quality.duplicate_percentage(sale_id), quality.min_value(amount), business_rule(positive_amount).
```

Clause names come from the contract, never from the data, so the text is safe to log with redaction on. More than ten clauses are cut off with "and N more". A run-level evaluation error (such as an unreadable dataset) is quoted after "could not be evaluated:". With `redact_values=True`, its exception detail is masked. For values and violating keys, read `exc.result`.

```python
from akad import DataContractError

try:
    validator.validate()
except DataContractError as exc:
    print(exc.result.overall_status, exc.result.error_message)
    raise
```

Under `on_breach: warn` neither is raised; check `result.overall_status` yourself.

## `ValidationResult`

```python
result.overall_status      # OverallStatus.COMPLIANT | BREACH | ERROR
result.is_breach           # bool
result.row_count           # int
result.failed_clauses      # List[ClauseResult] — status FAIL
result.errored_clauses     # List[ClauseResult] — status ERROR (a rule that couldn't be evaluated)
result.error_message       # str | None — set when the dataset couldn't be read

for c in result.failed_clauses:
    print(c.clause_type)   # e.g. "schema.allowed_values"
    print(c.clause_target) # column name
    print(c.message)       # human-readable explanation
```

### Months and violating keys

`periods` takes a range string (`"2023-12..2024-12"`), a single month (`"2024-06"`) or a `(first, last)` pair, and applies to contracts with a `periods` section. `max_keys` caps the `violating_keys` listed per rule; `0` lists all. See [Rules across rows, tables and months](rule-types.md#setup).

## `ClauseResult` fields for multi-row rules

Results of row, aggregate, reconciliation, temporal and transition rules carry three more fields. `business_rules` that declare a `source` carry `rule_id` and `source`. All three are `None` otherwise, and are left out of `to_dict()` and of the published JSON when unset.

```python
for c in result.failed_clauses:
    print(c.rule_id)          # str | None: the rule's name
    print(c.source)           # list[dict] | None: the clause(s) the rule enforces
    print(c.violating_keys)   # list[dict] | None: sorted, at most max_keys, e.g. [{"facility_id": "F4", "period": "2024-03"}]
```

## `validate_dataframe()` — for unit testing

```python
from akad.engine import validate_dataframe
import pandas as pd

df = pd.DataFrame({"sale_id": ["A", "B"], "amount": [10.0, 20.0]})
result = validate_dataframe(df, contract)

# Contracts with further datasets: pass them by alias.
result = validate_dataframe(df, contract, datasets={"gl": gl_df}, periods="2024-01..2024-12", max_keys=0)
```

## Custom validator plugin

```python
from akad.validators.base import Validator
from akad.models.result import ClauseResult, ClauseStatus

class MyValidator(Validator):
    def validate(self, df, contract, reader_last_modified):
        ok = df["amount"].sum() > 0
        return [ClauseResult(
            clause_type="custom.positive_total",
            clause_target="amount",
            status=ClauseStatus.PASS if ok else ClauseStatus.FAIL,
            expected="> 0",
            observed=str(df["amount"].sum()),
            message="" if ok else "Total amount must be positive",
        )]

DataContractValidator(
    contract_path="contracts/sales.yaml",
    extra_validators=[MyValidator()],
).validate()
```

## `akad.profiler` — programmatic contract inference

The same logic behind [`akad infer`](cli-reference.md#akad-infer-scaffold-a-starter-contract) is available as a library, if you'd rather generate a starter contract from code than the CLI:

```python
import pyarrow.parquet as pq
from akad.profiler import generate_contract, contract_to_yaml_dict

df = pq.read_table("data/daily_sales.parquet").to_pandas()

contract = generate_contract(
    df,
    name="daily_sales",
    dataset_format="parquet",
    owner_team="Data Engineering",
    owner_email="data@example.com",
    location="data/daily_sales.parquet",
)

print(contract_to_yaml_dict(contract))   # dict, ready for yaml.dump()
```

`generate_contract()` returns a fully-validated `DataContract` — same model the rest of the SDK uses — so it can be passed directly to `validate_dataframe()` without a round-trip through YAML. As with the CLI command, treat the result as a starting point: review `allowed_values` and volume bounds before relying on it.

## `akad.differ` — programmatic breaking-change detection

The same logic behind [`akad diff`](cli-reference.md#akad-diff-flag-breaking-changes-before-you-publish) is available as a library — useful for a pre-merge check that needs to do more than print to a terminal:

```python
from akad.contract_loader import load_contract
from akad.differ import DiffSeverity, diff_contracts

old = load_contract("contracts/daily_sales.yaml")
new = load_contract("contracts/daily_sales.next.yaml")

for entry in diff_contracts(old, new):
    print(entry.severity, entry.path, entry.message)

breaking = [e for e in diff_contracts(old, new) if e.severity == DiffSeverity.BREAKING]
if breaking:
    raise SystemExit(f"{len(breaking)} breaking change(s) — see above")
```

`diff_contracts()` is a pure function — no I/O — so it works equally well on two contracts loaded from files or built in memory (e.g. in a test asserting a proposed change is non-breaking).

For auto-generated signatures and docstrings, see the [API Reference](api-reference.md).
