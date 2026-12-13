with s as (
    select period,
           sum(case when stage = 1 then ecl_amount else 0 end) as e1,
           sum(case when stage = 2 then ecl_amount else 0 end) as e2,
           sum(case when stage = 3 then ecl_amount else 0 end) as e3
    from {{ ref('snapshot') }}
    group by period
),
g as (
    select period,
           sum(case when account = 'ECL_S1' then amount else 0 end) as e1,
           sum(case when account = 'ECL_S2' then amount else 0 end) as e2,
           sum(case when account = 'ECL_S3' then amount else 0 end) as e3
    from {{ ref('gl') }}
    group by period
)
select coalesce(s.period, g.period) as period
from s full join g on s.period = g.period
where round(coalesce(s.e1, 0), 2) <> round(coalesce(g.e1, 0), 2)
   or round(coalesce(s.e2, 0), 2) <> round(coalesce(g.e2, 0), 2)
   or round(coalesce(s.e3, 0), 2) <> round(coalesce(g.e3, 0), 2)
