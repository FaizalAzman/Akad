from akad.validators.base import Validator

from validators._common import cents, failure, usum, verdict


class RI_26(Validator):
    def __init__(self, tables):
        self.tables = tables

    def validate(self, df, contract, reader_last_modified):
        try:
            net = usum(df, ["period"], "amount", df["line"].isin(["transfer_in", "transfer_out"]))
            return verdict("RI_26", (cents(net) != 0).sum())
        except Exception as exc:
            return failure("RI_26", exc)
