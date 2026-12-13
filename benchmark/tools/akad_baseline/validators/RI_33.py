import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_33(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            first = self.tables["restructuring"].groupby("facility_id")["event_date"].min()
            event = first.reindex(df["facility_id"]).set_axis(df.index)
            month_end = df["period"] + pd.offsets.MonthEnd(0)
            bad = (df["rr_flag"] == True) & ~(event <= month_end)  # noqa: E712
            return verdict("RI_33", bad.sum())
        except Exception as exc:
            return failure("RI_33", exc)
