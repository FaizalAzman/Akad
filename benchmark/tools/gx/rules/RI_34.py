import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select distinct s.facility_id, s.period
        from {batch} as s
        join restructuring as r on r.facility_id = s.facility_id
          and r.event_date >= s.period
          and r.event_date <= date(s.period, 'start of month', '+1 month', '-1 day')
          and r.moratorium_only = 0
          and r.akpk_flag = 0
          and not (s.segment = 'retail' and r.retail_rate_increase_rm < 50)
        where s.stage >= 2
          and (s.ccris_rr_flag is null or s.ccris_rr_flag = 0)
    """),
]
