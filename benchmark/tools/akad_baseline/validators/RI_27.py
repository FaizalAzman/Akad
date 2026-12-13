from akad.validators.base import Validator

from validators._common import cents, failure, pct1, table, usum, verdict


class RI_27(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            t = table(*[usum(df, ["period"], "amount", df["account"] == a)
                        for a in ["ECL_S1", "ECL_S2", "REG_RESERVE", "FLOOR_BASE", "ECL_S3"]])
            have = cents(t[0] + t[1] + t[2])
            need = pct1(t[3] - t[4])
            return verdict("RI_27", (have < need).sum())
        except Exception as exc:
            return failure("RI_27", exc)
