import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select facility_id, period
        from (
          select s.facility_id as facility_id, s.period as period, s.dpd as dpd,
            date(s.period, 'start of month', '+1 month', '-1 day') as month_end,
            min(r.due_date) as d0, m.moratorium_start as m_start, m.moratorium_end as m_end
          from {batch} as s
          join (
            select facility_id, moratorium_start, moratorium_end
            from restructuring
            where moratorium_start is not null) as m on m.facility_id = s.facility_id
          left join repayment as r on r.facility_id = s.facility_id
            and r.due_date <= date(s.period, 'start of month', '+1 month', '-1 day')
            and (r.paid_date is null
                 or r.paid_date > date(s.period, 'start of month', '+1 month', '-1 day')
                 or round(r.amount_paid, 2) < round(r.amount_due, 2))
          group by s.facility_id, s.period, s.dpd, m.moratorium_start, m.moratorium_end)
        where coalesce(dpd, -1) <> case
          when d0 is null then 0
          else cast(round(julianday(month_end) - julianday(d0)) as integer)
             - case when m_end is null then 0
                    else cast(max(0, round(julianday(min(month_end, m_end))
                                           - julianday(max(date(d0, '+1 day'), m_start)) + 1))
                              as integer) end
          end
    """),
]
