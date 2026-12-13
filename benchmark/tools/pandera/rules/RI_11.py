import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~((df.dpd > 30) & ~df.sicr_override_flag.eq(True) & ~(df.stage >= 2))
    )],
    strict=False,
)
