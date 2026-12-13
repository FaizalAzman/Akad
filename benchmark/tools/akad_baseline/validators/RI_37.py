import pandas as pd
from akad.validators.base import Validator

from validators._common import cents, failure, units, verdict


class RI_37(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            rep, res = self.tables["repayment"], self.tables["restructuring"]
            mor = res[res["moratorium_start"].notna()].drop_duplicates("facility_id").set_index("facility_id")
            snap = df[df["facility_id"].isin(mor.index)]
            if snap.empty:
                return verdict("RI_37", 0)
            short = pd.Series((cents(units(rep["amount_paid"])) < cents(units(rep["amount_due"])))
                              & rep["amount_paid"].notna().to_numpy() & rep["amount_due"].notna().to_numpy(),
                              index=rep.index)
            month_end = snap["period"] + pd.offsets.MonthEnd(0)
            parts = []
            for end, rows in snap.groupby(month_end):
                unpaid = short | rep["paid_date"].isna() | (rep["paid_date"] > end)
                oldest = rep[(rep["due_date"] <= end) & unpaid].groupby("facility_id")["due_date"].min()
                parts.append(oldest.reindex(rows["facility_id"]).set_axis(rows.index))
            oldest = pd.concat(parts).reindex(snap.index)
            start = snap["facility_id"].map(mor["moratorium_start"])
            stop = snap["facility_id"].map(mor["moratorium_end"])
            lo = pd.concat([start, oldest + pd.Timedelta(days=1)], axis=1).max(axis=1)
            hi = pd.concat([stop, month_end], axis=1).min(axis=1)
            inside = ((hi - lo).dt.days + 1).clip(lower=0).where(stop.notna() & oldest.notna(), 0)
            expected = ((month_end - oldest).dt.days - inside).fillna(0)
            return verdict("RI_37", (snap["dpd"] != expected).sum())
        except Exception as exc:
            return failure("RI_37", exc)
