import numpy as np
import pandera.pandas as pa

TABLE = "movement"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda net: np.sign(net) * np.floor(np.abs(net) * 100 + 0.5 + 1e-6) == 0
        )(
            df.amount.where(df.line.isin(["transfer_in", "transfer_out"])).groupby(
                df.period, dropna=False).transform("sum")
        )
    )],
    strict=False,
)
