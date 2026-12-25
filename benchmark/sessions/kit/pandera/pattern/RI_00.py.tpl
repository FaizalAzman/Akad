import pandera.pandas as pa

TABLE = "{TABLE}"

SCHEMA = pa.DataFrameSchema(
    {"period": pa.Column(nullable=False)},
    strict=False,
)
