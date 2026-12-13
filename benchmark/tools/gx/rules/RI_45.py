import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select a.facility_id, a.period
        from {batch} as a
        join snapshot as b on b.facility_id = a.facility_id
          and b.period between date(a.period, '-6 months') and a.period
          and b.moratorium_flag = 1
        where a.moratorium_flag = 1
        group by a.facility_id, a.period
        having count(distinct b.period) = 7
    """),
]
