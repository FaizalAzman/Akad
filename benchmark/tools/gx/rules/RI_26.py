import great_expectations.expectations as gxe

TABLE = "movement"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select period
        from {batch}
        group by period
        having round(sum(case when line in ('transfer_in', 'transfer_out')
                              then amount else 0 end), 2) <> 0
    """),
]
