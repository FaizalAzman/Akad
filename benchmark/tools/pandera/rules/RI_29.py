import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    gl = batch["gl"]

    def cents(x):
        return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6)

    def bad_periods(df):
        snap = pd.DataFrame({
            "ecl12": df.ecl_amount.where(df.stage.isin([1, 2])),
            "base": df.outstanding_balance.where(df.floor_excluded.eq(False)),
            "ecl3": df.ecl_amount.where(df.stage.eq(3)),
        }).groupby(df.period).sum()
        reserve = gl.amount.where(gl.account.eq("REG_RESERVE")).groupby(gl.period).sum()
        both = snap.join(reserve.rename("reserve"), how="outer").fillna(0)
        short = cents(both.ecl12 + both.reserve) < cents((both.base - both.ecl3) * 0.01)
        return both.index[short.to_numpy()]

    def snapshot_periods(df):
        return ~df.period.isin(bad_periods(df))

    def ledger_only_periods(df):
        return bool(bad_periods(df).isin(df.period.dropna().unique()).all())

    return pa.DataFrameSchema(
        checks=[pa.Check(snapshot_periods), pa.Check(ledger_only_periods)], strict=False)
