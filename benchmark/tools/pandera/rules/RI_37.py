import numpy as np
import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    rep = batch["repayment"][["facility_id", "due_date", "paid_date", "amount_due", "amount_paid"]]
    mor = batch["restructuring"]
    window = mor[mor.moratorium_start.notna()].groupby("facility_id")[
        ["moratorium_start", "moratorium_end"]].first()

    def cents(x):
        return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5 + 1e-6)

    def days(s):
        return (s - pd.Timestamp("1970-01-01")).dt.days

    def dpd_without_moratorium_days(df):
        last = df.period + pd.offsets.MonthEnd(0)
        rows = pd.DataFrame({"rid": df.index, "facility_id": df.facility_id, "last": last})
        m = rows.merge(rep, on="facility_id")
        unpaid = (m.paid_date.isna() | (m.paid_date > m["last"])
                  | (cents(m.amount_paid) < cents(m.amount_due)))
        oldest = m[(m.due_date <= m["last"]) & unpaid].groupby("rid").due_date.min()
        d0 = oldest.reindex(df.index)
        start = pd.to_datetime(df.facility_id.map(window.moratorium_start))
        end = pd.to_datetime(df.facility_id.map(window.moratorium_end))
        inside = np.minimum(days(last), days(end)) - np.maximum(days(d0) + 1, days(start)) + 1
        inside = np.maximum(inside, 0).fillna(0)
        expected = (days(last) - days(d0) - inside).where(d0.notna(), 0)
        return ~df.facility_id.isin(window.index) | (df.dpd == expected)

    return pa.DataFrameSchema(checks=[pa.Check(dpd_without_moratorium_days)], strict=False)
