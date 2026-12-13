import numpy as np
import pandera.pandas as pa

TABLE = "gl"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda cents, total: cents(total(["ECL_S1", "ECL_S2", "REG_RESERVE"]))
            >= cents((total(["FLOOR_BASE"]) - total(["ECL_S3"])) * 0.01)
        )(
            lambda x: np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6),
            lambda accounts: df.amount.where(df.account.isin(accounts)).groupby(
                df.period, dropna=False).transform("sum"),
        )
    )],
    strict=False,
)
