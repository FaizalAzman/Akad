import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select s.facility_id, s.period
        from {batch} as s
        left join (
          select distinct facility_id
          from restructuring
          where moratorium_start is not null) as m on m.facility_id = s.facility_id
        left join repayment as r on r.facility_id = s.facility_id
          and r.due_date <= date(s.period, 'start of month', '+1 month', '-1 day')
          and (r.paid_date is null
               or r.paid_date > date(s.period, 'start of month', '+1 month', '-1 day')
               or round(r.amount_paid, 2) < round(r.amount_due, 2))
        where m.facility_id is null
        group by s.facility_id, s.period, s.dpd
        having coalesce(s.dpd, -1)
            <> coalesce(cast(round(julianday(date(s.period, 'start of month', '+1 month', '-1 day'))
                                   - julianday(min(r.due_date))) as integer), 0)
    """),
]
