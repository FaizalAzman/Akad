import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: df.floor_excluded.eq(True)
        == df.counterparty_class.isin(["govt_guaranteed", "bank", "dfi"])
    )],
    strict=False,
)
