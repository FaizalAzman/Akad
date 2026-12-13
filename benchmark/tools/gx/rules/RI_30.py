import great_expectations.expectations as gxe

TABLE = "movement"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select k.period, k.stage
        from (select period, stage from {batch} union select period, stage from snapshot) as k
        left join (
          select period, stage, sum(amount) as total
          from {batch}
          where line = 'closing'
          group by period, stage) as m on m.period = k.period and m.stage = k.stage
        left join (
          select period, stage, sum(ecl_amount) as total
          from snapshot
          group by period, stage) as s on s.period = k.period and s.stage = k.stage
        where round(coalesce(m.total, 0), 2) <> round(coalesce(s.total, 0), 2)
    """),
]
