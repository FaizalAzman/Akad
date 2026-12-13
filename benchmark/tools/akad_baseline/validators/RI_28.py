from akad.validators.base import Validator

from validators._common import cents, failure, table, usum, verdict


class RI_28(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            gl = self.tables["gl"]
            t = table(usum(df, ["period"], "outstanding_balance"),
                      usum(gl, ["period"], "amount", gl["account"] == "GROSS_FINANCING"))
            return verdict("RI_28", (cents(t[0]) != cents(t[1])).sum())
        except Exception as exc:
            return failure("RI_28", exc)
