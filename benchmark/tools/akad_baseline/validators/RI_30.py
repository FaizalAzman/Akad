from akad.validators.base import Validator

from validators._common import cents, failure, table, usum, verdict


class RI_30(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            snap = self.tables["snapshot"]
            t = table(usum(df, ["period", "stage"], "amount", df["line"] == "closing"),
                      usum(snap, ["period", "stage"], "ecl_amount"))
            return verdict("RI_30", (cents(t[0]) != cents(t[1])).sum())
        except Exception as exc:
            return failure("RI_30", exc)
