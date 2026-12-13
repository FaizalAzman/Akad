import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~(df.poci_flag.eq(False)
                     & ((df.impaired_flag.eq(True) & df.stage.notna() & df.stage.ne(3))
                        | (df.impaired_flag.eq(False) & df.stage.eq(3))))
    )],
    strict=False,
)
