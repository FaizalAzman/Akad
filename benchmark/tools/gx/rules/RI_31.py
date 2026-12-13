import great_expectations.expectations as gxe

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select p.period
        from (select period from {batch} union select period from gl) as p
        left join (
          select period,
            sum(case when stage = 1 then ecl_amount else 0 end) as e1,
            sum(case when stage = 2 then ecl_amount else 0 end) as e2,
            sum(case when stage = 3 then ecl_amount else 0 end) as e3
          from {batch}
          group by period) as s on s.period = p.period
        left join (
          select period,
            sum(case when account = 'ECL_S1' then amount else 0 end) as g1,
            sum(case when account = 'ECL_S2' then amount else 0 end) as g2,
            sum(case when account = 'ECL_S3' then amount else 0 end) as g3
          from gl
          group by period) as g on g.period = p.period
        where round(coalesce(s.e1, 0), 2) <> round(coalesce(g.g1, 0), 2)
           or round(coalesce(s.e2, 0), 2) <> round(coalesce(g.g2, 0), 2)
           or round(coalesce(s.e3, 0), 2) <> round(coalesce(g.g3, 0), 2)
    """),
]
