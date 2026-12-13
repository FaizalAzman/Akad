import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "restructuring"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeBetween(
        column="compensation_capitalised", min_value=-0.005, max_value=0.005,
        strict_min=True, strict_max=True, row_condition=Column("kind") == "restructure"),
    gxe.ExpectColumnValuesToNotBeNull(
        column="compensation_capitalised", row_condition=Column("kind") == "restructure"),
]
