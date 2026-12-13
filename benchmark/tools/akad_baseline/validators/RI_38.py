import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_38(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            live = (df["outstanding_balance"] > 0) & (df["status"] == "active")
            nxt = pd.DataFrame({"facility_id": df["facility_id"][live],
                                "period": df["period"][live] + pd.DateOffset(months=1)})
            nxt = nxt[nxt["period"] <= df["period"].max()].drop_duplicates()
            have = pd.MultiIndex.from_frame(df[["facility_id", "period"]])
            missing = ~pd.MultiIndex.from_frame(nxt).isin(have)
            return verdict("RI_38", missing.sum())
        except Exception as exc:
            return failure("RI_38", exc)
