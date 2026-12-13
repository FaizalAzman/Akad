import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeInSet(
        column="floor_excluded", value_set=[True],
        row_condition=Column("counterparty_class").is_in(["govt_guaranteed", "bank", "dfi"])),
    gxe.ExpectColumnValuesToBeInSet(
        column="floor_excluded", value_set=[False],
        row_condition=Column("counterparty_class").is_not_in(["govt_guaranteed", "bank", "dfi"])
        | Column("counterparty_class").is_null()),
    gxe.ExpectColumnValuesToNotBeNull(column="floor_excluded"),
]
