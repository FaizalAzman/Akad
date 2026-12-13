import numpy as np
import pandera.pandas as pa

TABLE = "restructuring"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~(df.kind.eq("restructure")
                     & ~(np.sign(df.compensation_capitalised)
                         * np.floor(np.abs(df.compensation_capitalised) * 100 + 0.5 + 1e-6)
                         == 0))
    )],
    strict=False,
)
