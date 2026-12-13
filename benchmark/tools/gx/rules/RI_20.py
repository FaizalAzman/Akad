import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "restructuring"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToNotBeNull(
        column="upgrade_evidence_ref",
        row_condition=Column("grade_after") < Column("grade_before")),
]
