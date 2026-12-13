with s as (
    select period, sum(profit_income) as v
    from {{ ref('snapshot') }}
    where stage = 3
    group by period
),
g as (
    select period, sum(amount) as v
    from {{ ref('gl') }}
    where account = 'PROFIT_INC_IMPAIRED'
    group by period
)
select coalesce(s.period, g.period) as period
from s full join g on s.period = g.period
where round(coalesce(s.v, 0), 2) <> round(coalesce(g.v, 0), 2)
