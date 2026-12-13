import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "restructuring"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToNotBeNull(
        column="new_aqad_ref", row_condition=Column("kind") == "restructure"),
]
