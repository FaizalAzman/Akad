# Workflow

## Step 1 — Check contract syntax in CI

```bash
akad check --contract contracts/sales.yaml --strict
# OK  daily_sales v1.0.0 — contract is valid
```

Store contracts in Git alongside your pipeline code (or in a versioned S3 bucket) so every change is reviewed via pull request and checked with `akad diff`.

## Step 2 — Catch breaking changes before merge

```bash
akad diff --old contracts/sales_v1.yaml --new contracts/sales_v2.yaml
# Exit code 0 if non-breaking, 1 if any breaking change is detected.
```

## Step 3 — Validate in your pipeline

```python
from akad import DataContractValidator, DataContractBreachError

result = DataContractValidator(
    contract_path="contracts/sales.yaml",
    on_breach="fail",
    on_error="fail",
).validate()

print(result.overall_status)    # COMPLIANT
print(result.row_count)         # 48203
print(result.run_id)            # 32-char hex run identifier
```

You can also validate an in-memory pandas DataFrame or PyArrow `Table`/`RecordBatch` with the exact same breach/error gating:

```python
result = DataContractValidator(
    contract_path="contracts/sales.yaml",
    on_breach="fail",
).validate_dataframe(df)
```

## Step 4 — Use in Airflow

```python
from airflow.sdk import dag, task
from akad import DataContractValidator

@dag(schedule="@daily", ...)
def sales_pipeline():

    @task
    def extract_and_load() -> int:
        # write dataset to /data/sales/daily.parquet (or S3 / Iceberg)
        ...

    @task
    def validate(row_count: int) -> str:
        result = DataContractValidator(
            contract_path="contracts/sales.yaml",
            on_breach="fail",
            on_error="fail",
        ).validate()
        return result.overall_status.value

    @task
    def transform(status: str) -> None:
        ...  # only runs when validation passes

    rows = extract_and_load()
    status = validate(rows)
    transform(status)
```

On breach or evaluation error: `validate` raises `DataContractBreachError` / `DataContractEvaluationError` → Airflow marks the task FAILED, triggers your DAG's existing alerting (`on_failure_callback`, Slack, PagerDuty), and skips `transform` — bad data never reaches downstream consumers.
