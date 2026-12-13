import pandas as pd
from akad.validators.base import Validator

from validators._common import failure, verdict


class RI_34(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            ev = self.tables["restructuring"]
            base = (ev["moratorium_only"] == False) & (ev["akpk_flag"] == False)  # noqa: E712
            month = ev["event_date"].to_numpy().astype("datetime64[M]").astype("datetime64[ns]")
            g = pd.DataFrame({"facility_id": ev["facility_id"], "period": month, "base": base,
                              "big": base & (ev["retail_rate_increase_rm"] >= 50)})
            g = g.groupby(["facility_id", "period"], as_index=False)[["base", "big"]].max()
            j = df[["facility_id", "period"]].merge(g, on=["facility_id", "period"], how="left")
            j = j.fillna({"base": False, "big": False}).astype({"base": bool, "big": bool})
            retail_like = ((df["segment"] == "retail") | df["segment"].isna()).to_numpy()
            qualifies = pd.Series(j["big"].where(retail_like, j["base"]).to_numpy(), index=df.index)
            bad = (df["stage"] >= 2) & qualifies & (df["ccris_rr_flag"] != True)  # noqa: E712
            return verdict("RI_34", bad.sum())
        except Exception as exc:
            return failure("RI_34", exc)
