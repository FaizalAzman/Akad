import great_expectations.expectations as gxe

TABLE = "{TABLE}"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToNotBeNull(column="period"),
]
