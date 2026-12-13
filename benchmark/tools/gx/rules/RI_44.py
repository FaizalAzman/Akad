import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select s.facility_id, s.period
        from {batch} as s
        join snapshot as p on p.facility_id = s.facility_id
          and p.period = date(s.period, '-1 month')
          and p.ccris_rr_flag = 1
        left join snapshot as w on w.facility_id = s.facility_id
          and w.period between date(s.period, '-11 months') and s.period
          and w.period_paid_in_full = 1
        where s.segment = 'retail'
          and s.ccris_rr_flag = 0
          and s.period >= date((select min(period) from snapshot), '+11 months')
          and date(s.period, 'start of month', '+1 month', '-1 day') >= '2024-12-05'
        group by s.facility_id, s.period
        having count(distinct w.period) < 12
    """),
]
