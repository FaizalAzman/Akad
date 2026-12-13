import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_45(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            month = (df["period"].dt.year * 12 + df["period"].dt.month).fillna(-1).astype("int64")
            on = df["moratorium_flag"] == True  # noqa: E712
            d = pd.DataFrame({"fid": df["facility_id"][on], "m": month[on]}).drop_duplicates()
            d = d.sort_values(["fid", "m"])
            new_run = (d["fid"] != d["fid"].shift()) | (d["m"] != d["m"].shift() + 1)
            position = d.groupby(new_run.cumsum()).cumcount() + 1
            return verdict("RI_45", (position > 6).sum())
        except Exception as exc:
            return failure("RI_45", exc)
