import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeInSet(
        column="impaired_flag", value_set=[True],
        row_condition=(Column("repay_interval_months") >= 3) & (Column("dpd") > 0)),
    gxe.ExpectColumnValuesToNotBeNull(
        column="impaired_flag",
        row_condition=(Column("repay_interval_months") >= 3) & (Column("dpd") > 0)),
]
