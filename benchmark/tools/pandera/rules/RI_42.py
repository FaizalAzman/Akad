import numpy as np
import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda mi: (
                lambda at: ~(
                    at(1).isin(at(0)[df.impaired_flag.eq(True)])
                    & df.impaired_flag.eq(False) & df.rr_flag.eq(True)
                    & (mi >= mi.min() + 5)
                    & ~np.logical_and.reduce([
                        at(j).isin(at(0)[df.period_paid_in_full.eq(True)
                                         & df.on_revised_terms.eq(True)])
                        for j in range(6)])
                )
            )(lambda d: df.facility_id + "|" + (mi - d).astype(str))
        )(df.period.dt.year * 12 + df.period.dt.month)
    )],
    strict=False,
)
