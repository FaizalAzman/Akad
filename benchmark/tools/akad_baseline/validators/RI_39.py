import pandas as pd
from akad.validators.base import Validator

from validators._common import cents, failure, usum, verdict


class RI_39(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            opening = usum(df, ["stage", "period"], "amount", df["line"] == "opening")
            closing = usum(df, ["stage", "period"], "amount", df["line"] == "closing")
            closing.index = pd.MultiIndex.from_arrays(
                [closing.index.get_level_values("stage"),
                 closing.index.get_level_values("period") + pd.DateOffset(months=1)],
                names=["stage", "period"])
            keys = pd.MultiIndex.from_frame(
                df[["stage", "period"]].astype({"stage": "float64"}).drop_duplicates())
            prev = closing.reindex(keys)
            have = opening.reindex(keys).fillna(0).astype("int64")
            bad = prev.notna() & (cents(have) != cents(prev.fillna(0).astype("int64")))
            return verdict("RI_39", bad.sum())
        except Exception as exc:
            return failure("RI_39", exc)
