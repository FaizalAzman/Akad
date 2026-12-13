import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~((df.stage.eq(1) & ~df.ecl_basis.eq("12m"))
                     | (df.stage.isin([2, 3]) & ~df.ecl_basis.eq("lifetime")))
    )],
    strict=False,
)
