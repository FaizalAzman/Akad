import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeInSet(
        column="ecl_basis", value_set=["12m"], row_condition=Column("stage") == 1),
    gxe.ExpectColumnValuesToBeInSet(
        column="ecl_basis", value_set=["lifetime"], row_condition=Column("stage").is_in([2, 3])),
    gxe.ExpectColumnValuesToNotBeNull(
        column="ecl_basis", row_condition=Column("stage").is_in([1, 2, 3])),
]
