import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    rep = batch["repayment"][["facility_id", "due_date", "paid_date", "amount_due", "amount_paid"]]
    mor = batch["restructuring"]
    with_moratorium = set(mor.facility_id[mor.moratorium_start.notna()])

    def cents(x):
        return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6)

    def dpd_from_instalments(df):
        last = df.period + pd.offsets.MonthEnd(0)
        rows = pd.DataFrame({"rid": df.index, "facility_id": df.facility_id, "last": last})
        m = rows.merge(rep, on="facility_id")
        unpaid = (m.paid_date.isna() | (m.paid_date > m["last"])
                  | (cents(m.amount_paid) < cents(m.amount_due)))
        oldest = m[(m.due_date <= m["last"]) & unpaid].groupby("rid").due_date.min()
        expected = (last - oldest.reindex(df.index)).dt.days.fillna(0)
        return df.facility_id.isin(with_moratorium) | (df.dpd == expected)

    return pa.DataFrameSchema(checks=[pa.Check(dpd_from_instalments)], strict=False)
