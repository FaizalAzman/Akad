# Installation

```bash
pip install akad-framework                   # core — Airflow workers, pipelines
pip install "akad-framework[rules]"          # + DuckDB for row/aggregate/reconciliation/temporal/transition rules
pip install "akad-framework[iceberg]"        # + Apache Iceberg reader (pyiceberg)
pip install "akad-framework[all]"            # everything
```

The core install (`pip install akad-framework`) requires Python 3.11+ and pulls in only what a pipeline worker needs to *run validation*: `pandas`, `pyarrow`, `pydantic`, `pyyaml`, `sqlalchemy`, and `typer`.

| Extra | Adds | Use case |
|---|---|---|
| *(none)* | Core validation engine + CLI | Airflow workers, Glue, CI gates, any pipeline calling `DataContractValidator` |
| `[rules]` | DuckDB | Row, aggregate, reconciliation, temporal, and transition rules |
| `[iceberg]` | PyIceberg | Reading Apache Iceberg tables (`format: iceberg`) |
| `[all]` | Both of the above | Full lakehouse & regulatory rule engine |
