import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeInSet(column="stage", value_set=[1, 2, 3]),
    gxe.ExpectColumnValuesToNotBeNull(column="stage"),
]
