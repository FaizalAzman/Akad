import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select distinct p.facility_id, date(p.period, '+1 month') as period
        from {batch} as p
        left join snapshot as n on n.facility_id = p.facility_id
          and n.period = date(p.period, '+1 month')
        where p.outstanding_balance > 0
          and p.status = 'active'
          and n.facility_id is null
          and date(p.period, '+1 month') <= (select max(period) from snapshot)
    """),
]
