import great_expectations.expectations as gxe

TABLE = "gl"
EXPECTATIONS = [
    gxe.UnexpectedRowsExpectation(unexpected_rows_query="""
        select period
        from (
          select period,
            cast(round(100 * sum(case when account in ('ECL_S1', 'ECL_S2', 'REG_RESERVE')
                                      then amount else 0 end)) as integer) as held,
            cast(round(100 * sum(case account when 'FLOOR_BASE' then amount
                                              when 'ECL_S3' then -amount
                                              else 0 end)) as integer) as base
          from {batch}
          group by period)
        where held < case when base < 0 then -((50 - base) / 100) else (base + 50) / 100 end
    """),
]
