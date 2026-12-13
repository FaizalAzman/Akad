import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    {"stage": pa.Column(checks=pa.Check.isin([1, 2, 3]), nullable=False)},
    strict=False,
)
