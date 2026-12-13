from akad.validators.base import Validator

from validators._common import cents, failure, table, usum, verdict

LINES = ["opening", "transfer_in", "transfer_out", "new_originated", "derecognised",
         "remeasurement", "write_off"]


class RI_25(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            t = table(usum(df, ["period", "stage"], "amount", df["line"].isin(LINES)),
                      usum(df, ["period", "stage"], "amount", df["line"] == "closing"))
            return verdict("RI_25", (cents(t[0]) != cents(t[1])).sum())
        except Exception as exc:
            return failure("RI_25", exc)
