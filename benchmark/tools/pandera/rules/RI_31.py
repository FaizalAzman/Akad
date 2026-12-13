import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    gl = batch["gl"]

    def cents(x):
        return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6)

    def bad_periods(df):
        periods = pd.Index(df.period.dropna().unique()).union(pd.Index(gl.period.dropna().unique()))
        bad = periods[:0]
        for k in (1, 2, 3):
            snap = df.ecl_amount.where(df.stage.eq(k)).groupby(df.period).sum()
            ledger = gl.amount.where(gl.account.eq(f"ECL_S{k}")).groupby(gl.period).sum()
            differs = cents(snap.reindex(periods, fill_value=0)) != cents(
                ledger.reindex(periods, fill_value=0))
            bad = bad.union(periods[differs.to_numpy()])
        return bad

    def snapshot_periods(df):
        return ~df.period.isin(bad_periods(df))

    def ledger_only_periods(df):
        return bool(bad_periods(df).isin(df.period.dropna().unique()).all())

    return pa.DataFrameSchema(
        checks=[pa.Check(snapshot_periods), pa.Check(ledger_only_periods)], strict=False)
