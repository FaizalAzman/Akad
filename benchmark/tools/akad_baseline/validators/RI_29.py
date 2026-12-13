from akad.validators.base import Validator

from validators._common import cents, failure, pct1, table, usum, verdict


class RI_29(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            gl = self.tables["gl"]
            t = table(usum(df, ["period"], "ecl_amount", df["stage"].isin([1, 2])),
                      usum(gl, ["period"], "amount", gl["account"] == "REG_RESERVE"),
                      usum(df, ["period"], "outstanding_balance", df["floor_excluded"] == False),  # noqa: E712
                      usum(df, ["period"], "ecl_amount", df["stage"] == 3))
            have = cents(t[0] + t[1])
            need = pct1(t[2] - t[3])
            return verdict("RI_29", (have < need).sum())
        except Exception as exc:
            return failure("RI_29", exc)
