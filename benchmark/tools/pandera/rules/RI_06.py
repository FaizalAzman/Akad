import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(lambda df: ~((df.months_in_arrears > 3) & ~df.impaired_flag.eq(True)))],
    strict=False,
)
