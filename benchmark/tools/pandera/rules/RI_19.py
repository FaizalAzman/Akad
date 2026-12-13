import pandas as pd
import pandera.pandas as pa

TABLE = "restructuring"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~(df.moratorium_end.notna()
                     & ~(df.moratorium_end <= df.application_date + pd.DateOffset(months=6)))
    )],
    strict=False,
)
