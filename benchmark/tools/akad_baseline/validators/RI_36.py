import pandas as pd
from akad.validators.base import Validator

from validators._common import cents, failure, units, verdict


class RI_36(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            rep, res = self.tables["repayment"], self.tables["restructuring"]
            with_mor = res.loc[res["moratorium_start"].notna(), "facility_id"]
            snap = df[~df["facility_id"].isin(with_mor)]
            if snap.empty:
                return verdict("RI_36", 0)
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
            expected = (month_end - oldest).dt.days.fillna(0)
            return verdict("RI_36", (snap["dpd"] != expected).sum())
        except Exception as exc:
            return failure("RI_36", exc)
