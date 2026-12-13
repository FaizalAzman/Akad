import numpy as np
import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda mi: (
                lambda at: ~(
                    df.moratorium_flag.eq(True)
                    & np.logical_and.reduce([
                        at(j).isin(at(0)[df.moratorium_flag.eq(True)]) for j in range(1, 7)])
                )
            )(lambda d: df.facility_id + "|" + (mi - d).astype(str))
        )(df.period.dt.year * 12 + df.period.dt.month)
    )],
    strict=False,
)
