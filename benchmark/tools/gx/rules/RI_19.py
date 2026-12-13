import great_expectations.expectations as gxe

TABLE = "restructuring"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select event_id
        from {batch}
        where moratorium_end is not null
          and moratorium_end > coalesce(min(
            date(application_date, 'start of month', '+6 months',
                 '+' || (strftime('%d', application_date) - 1) || ' days'),
            date(application_date, 'start of month', '+7 months', '-1 day')), '')
    """),
]
