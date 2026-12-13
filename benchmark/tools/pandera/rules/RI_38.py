import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: (
            lambda mi: (
                lambda at: ~(
                    df.status.eq("active") & (df.outstanding_balance > 0)
                    & (mi + 1).isin(mi.unique()) & ~at(-1).isin(at(0))
                )
            )(lambda d: df.facility_id + "|" + (mi - d).astype(str))
        )(df.period.dt.year * 12 + df.period.dt.month)
    )],
    strict=False,
)
