import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~((df.dpd > 90) & ~df.default_override_flag.eq(True) & ~df.stage.eq(3))
    )],
    strict=False,
)
