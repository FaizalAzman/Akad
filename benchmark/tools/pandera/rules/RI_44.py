import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda mi: (
                lambda at: ~(
                    df.segment.eq("retail")
                    & (df.period + pd.offsets.MonthEnd(0) >= pd.Timestamp("2024-12-05"))
                    & at(1).isin(at(0)[df.ccris_rr_flag.eq(True)])
                    & df.ccris_rr_flag.eq(False)
                    & (mi >= mi.min() + 11)
                    & ~np.logical_and.reduce([
                        at(j).isin(at(0)[df.period_paid_in_full.eq(True)]) for j in range(12)])
                )
            )(lambda d: df.facility_id + "|" + (mi - d).astype(str))
        )(df.period.dt.year * 12 + df.period.dt.month)
    )],
    strict=False,
)
