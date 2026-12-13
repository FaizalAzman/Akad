import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_44(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            month = (df["period"].dt.year * 12 + df["period"].dt.month).fillna(-1).astype("int64")
            fid = df["facility_id"]
            paid = df["period_paid_in_full"] == True  # noqa: E712
            d = pd.DataFrame({"fid": fid[paid], "m": month[paid]}).drop_duplicates()
            d = d.sort_values(["fid", "m"])
            new_run = (d["fid"] != d["fid"].shift()) | (d["m"] != d["m"].shift() + 1)
            run = (d.groupby(new_run.cumsum()).cumcount() + 1).set_axis(pd.MultiIndex.from_frame(d))
            rows = pd.MultiIndex.from_arrays([fid, month])
            run_at_t = run.reindex(rows).fillna(0).to_numpy()
            lifted = df["ccris_rr_flag"] == True  # noqa: E712
            prev = pd.MultiIndex.from_arrays([fid[lifted], month[lifted] + 1])
            first = month[df["period"].notna()].min()
            in_force = ((df["period"] + pd.offsets.MonthEnd(0)) >= pd.Timestamp("2024-12-05")).to_numpy()
            bad = (rows.isin(prev) & (df["ccris_rr_flag"] == False).to_numpy()  # noqa: E712
                   & (df["segment"] == "retail").to_numpy() & in_force
                   & (month >= first + 11).to_numpy() & (run_at_t < 12))
            return verdict("RI_44", bad.sum())
        except Exception as exc:
            return failure("RI_44", exc)
