import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_41(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            ev = self.tables["restructuring"]
            impaired = df["impaired_flag"] == True  # noqa: E712
            prev_impaired = pd.MultiIndex.from_arrays(
                [df["facility_id"][impaired], df["period"][impaired] + pd.DateOffset(months=1)])
            month = ev["event_date"].to_numpy().astype("datetime64[M]").astype("datetime64[ns]")
            event_month = pd.MultiIndex.from_arrays([ev["facility_id"], month])
            rows = pd.MultiIndex.from_frame(df[["facility_id", "period"]])
            bad = rows.isin(prev_impaired) & rows.isin(event_month) & ~impaired.to_numpy()
            return verdict("RI_41", bad.sum())
        except Exception as exc:
            return failure("RI_41", exc)
