import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select distinct s.facility_id, s.period
        from {batch} as s
        join snapshot as p on p.facility_id = s.facility_id
          and p.period = date(s.period, '-1 month')
          and p.impaired_flag = 1
        join (
          select distinct facility_id, strftime('%Y-%m-01', event_date) as event_month
          from restructuring) as e on e.facility_id = s.facility_id
          and e.event_month = s.period
        where s.impaired_flag is null or s.impaired_flag = 0
    """),
]
