import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select s.facility_id, s.period
        from {batch} as s
        left join (
          select facility_id, min(event_date) as first_event
          from restructuring
          group by facility_id) as r on r.facility_id = s.facility_id
        where s.rr_flag = 1
          and (r.first_event is null
               or r.first_event > date(s.period, 'start of month', '+1 month', '-1 day'))
    """),
]
