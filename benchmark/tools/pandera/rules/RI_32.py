import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    gl = batch["gl"]

    def cents(x):
        return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6)

    def bad_periods(df):
        snap = df.profit_income.where(df.stage.eq(3)).groupby(df.period).sum().rename("snap")
        ledger = gl.amount.where(gl.account.eq("PROFIT_INC_IMPAIRED")).groupby(gl.period).sum()
        both = pd.concat([snap, ledger.rename("ledger")], axis=1).fillna(0)
        return both.index[(cents(both.snap) != cents(both.ledger)).to_numpy()]

    def snapshot_periods(df):
        return ~df.period.isin(bad_periods(df))

    def ledger_only_periods(df):
        return bool(bad_periods(df).isin(df.period.dropna().unique()).all())

    return pa.DataFrameSchema(
        checks=[pa.Check(snapshot_periods), pa.Check(ledger_only_periods)], strict=False)
