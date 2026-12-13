with s as (
    select period, sum(outstanding_balance) as v
    from {{ ref('snapshot') }}
    group by period
),
g as (
    select period, sum(amount) as v
    from {{ ref('gl') }}
    where account = 'GROSS_FINANCING'
    group by period
)
select coalesce(s.period, g.period) as period
from s full join g on s.period = g.period
where round(coalesce(s.v, 0), 2) <> round(coalesce(g.v, 0), 2)
