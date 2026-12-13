import numpy as np
import pandera.pandas as pa

TABLE = "movement"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda cents, key: (
                lambda prev: ~(
                    df.line.eq("opening") & prev.notna() & ~(cents(df.amount) == cents(prev))
                )
            )(key(1).map(
                df.amount[df.line.eq("closing")].groupby(key(0)[df.line.eq("closing")]).sum()
            ))
        )(
            lambda x: np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6),
            lambda d: df.stage.astype(str) + "|"
            + (df.period.dt.year * 12 + df.period.dt.month - d).astype(str),
        )
    )],
    strict=False,
)
