import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select period
        from (
          select p.period as period,
            cast(round(100 * (coalesce(s.ecl12, 0) + coalesce(g.reserve, 0))) as integer) as held,
            cast(round(100 * (coalesce(s.base, 0) - coalesce(s.ecl3, 0))) as integer) as base
          from (select period from {batch} union select period from gl) as p
          left join (
            select period,
              sum(case when stage in (1, 2) then ecl_amount else 0 end) as ecl12,
              sum(case when stage = 3 then ecl_amount else 0 end) as ecl3,
              sum(case when floor_excluded = 0 then outstanding_balance else 0 end) as base
            from {batch}
            group by period) as s on s.period = p.period
          left join (
            select period, sum(amount) as reserve
            from gl
            where account = 'REG_RESERVE'
            group by period) as g on g.period = p.period)
        where held < case when base < 0 then -((50 - base) / 100) else (base + 50) / 100 end
    """),
]
