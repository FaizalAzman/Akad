import great_expectations.expectations as gxe

TABLE = "movement"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select period, stage
        from {batch}
        group by period, stage
        having round(sum(case when line in ('opening', 'transfer_in', 'transfer_out',
                                            'new_originated', 'derecognised',
                                            'remeasurement', 'write_off')
                              then amount else 0 end), 2)
            <> round(sum(case when line = 'closing' then amount else 0 end), 2)
    """),
]
