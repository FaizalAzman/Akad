import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToNotBeNull(column="rr_flag"),
]
