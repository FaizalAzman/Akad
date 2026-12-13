import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(lambda df: ~((df.dpd > 90) & ~df.impaired_flag.eq(True)))],
    strict=False,
)
