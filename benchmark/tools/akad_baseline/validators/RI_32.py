from akad.validators.base import Validator

from validators._common import cents, failure, table, usum, verdict


class RI_32(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            gl = self.tables["gl"]
            t = table(usum(df, ["period"], "profit_income", df["stage"] == 3),
                      usum(gl, ["period"], "amount", gl["account"] == "PROFIT_INC_IMPAIRED"))
            return verdict("RI_32", (cents(t[0]) != cents(t[1])).sum())
        except Exception as exc:
            return failure("RI_32", exc)
