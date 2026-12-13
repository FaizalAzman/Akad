import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(lambda df: ~(df.weakness_flag.eq(True) & ~df.impaired_flag.eq(True)))],
    strict=False,
)
