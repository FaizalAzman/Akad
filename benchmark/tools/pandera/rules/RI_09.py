import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~((df.repay_interval_months >= 3) & (df.dpd > 0) & ~df.impaired_flag.eq(True))
    )],
    strict=False,
)
