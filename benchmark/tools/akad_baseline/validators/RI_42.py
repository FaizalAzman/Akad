import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_42(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            month = (df["period"].dt.year * 12 + df["period"].dt.month).fillna(-1).astype("int64")
            fid = df["facility_id"]
            clean = (df["period_paid_in_full"] == True) & (df["on_revised_terms"] == True)  # noqa: E712
            d = pd.DataFrame({"fid": fid[clean], "m": month[clean]}).drop_duplicates()
            d = d.sort_values(["fid", "m"])
            new_run = (d["fid"] != d["fid"].shift()) | (d["m"] != d["m"].shift() + 1)
            run = (d.groupby(new_run.cumsum()).cumcount() + 1).set_axis(pd.MultiIndex.from_frame(d))
            rows = pd.MultiIndex.from_arrays([fid, month])
            run_at_t = run.reindex(rows).fillna(0).to_numpy()
            impaired = df["impaired_flag"] == True  # noqa: E712
            prev = pd.MultiIndex.from_arrays([fid[impaired], month[impaired] + 1])
            first = month[df["period"].notna()].min()
            bad = (rows.isin(prev) & (df["impaired_flag"] == False).to_numpy()  # noqa: E712
                   & (df["rr_flag"] == True).to_numpy() & (month >= first + 5).to_numpy()  # noqa: E712
                   & (run_at_t < 6))
            return verdict("RI_42", bad.sum())
        except Exception as exc:
            return failure("RI_42", exc)
