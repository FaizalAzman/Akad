import numpy as np
import pandera.pandas as pa

TABLE = "movement"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda cents, total: cents(total(df.line.isin(
                ["opening", "transfer_in", "transfer_out", "new_originated",
                 "derecognised", "remeasurement", "write_off"])))
            == cents(total(df.line.eq("closing")))
        )(
            lambda x: np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6),
            lambda mask: df.amount.where(mask).groupby(
                [df.period, df.stage], dropna=False).transform("sum"),
        )
    )],
    strict=False,
)
