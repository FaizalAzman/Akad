import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "movement"


def schema(batch):
    snapshot = batch["snapshot"]

    def cents(x):
        return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6)

    def bad_keys(df):
        closing = df.amount.where(df.line.eq("closing")).groupby([df.period, df.stage]).sum()
        ecl = snapshot.ecl_amount.groupby([snapshot.period, snapshot.stage]).sum()
        both = pd.concat([closing.rename("closing"), ecl.rename("ecl")], axis=1).fillna(0)
        return both.index[(cents(both.closing) != cents(both.ecl)).to_numpy()]

    def movement_keys(df):
        keys = pd.MultiIndex.from_arrays([df.period, df.stage])
        return pd.Series(~keys.isin(bad_keys(df).tolist()), index=df.index)

    def snapshot_only_keys(df):
        keys = pd.MultiIndex.from_arrays([df.period, df.stage])
        return bool(bad_keys(df).isin(keys.tolist()).all())

    return pa.DataFrameSchema(
        checks=[pa.Check(movement_keys), pa.Check(snapshot_only_keys)], strict=False)
