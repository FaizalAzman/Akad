from akad.validators.base import Validator

from validators._common import cents, failure, table, usum, verdict


class RI_31(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            gl = self.tables["gl"]
            t = table(*[s for k in (1, 2, 3) for s in (
                usum(df, ["period"], "ecl_amount", df["stage"] == k),
                usum(gl, ["period"], "amount", gl["account"] == f"ECL_S{k}"))])
            bad = (cents(t[0]) != cents(t[1])) | (cents(t[2]) != cents(t[3])) | (cents(t[4]) != cents(t[5]))
            return verdict("RI_31", bad.sum())
        except Exception as exc:
            return failure("RI_31", exc)
