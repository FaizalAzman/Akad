with s as (
    select period, stage, sum(ecl_amount) as v
    from {{ ref('snapshot') }}
    where stage is not null
    group by period, stage
),
m as (
    select period, stage, sum(amount) as v
    from {{ ref('movement') }}
    where line = 'closing'
    group by period, stage
)
select coalesce(s.period, m.period) as period, coalesce(s.stage, m.stage) as stage
from s full join m on s.period = m.period and s.stage = m.stage
where round(coalesce(s.v, 0), 2) <> round(coalesce(m.v, 0), 2)
