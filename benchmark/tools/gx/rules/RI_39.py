import great_expectations.expectations as gxe

TABLE = "movement"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select o.stage, o.period
        from {batch} as o
        join movement as c on c.stage = o.stage
          and c.period = date(o.period, '-1 month')
          and c.line = 'closing'
        where o.line = 'opening'
          and round(o.amount, 2) <> round(c.amount, 2)
    """),
]
