import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select p.period
        from (select period from {batch} union select period from gl) as p
        left join (
          select period, sum(profit_income) as total
          from {batch}
          where stage = 3
          group by period) as s on s.period = p.period
        left join (
          select period, sum(amount) as total
          from gl
          where account = 'PROFIT_INC_IMPAIRED'
          group by period) as g on g.period = p.period
        where round(coalesce(s.total, 0), 2) <> round(coalesce(g.total, 0), 2)
    """),
]
