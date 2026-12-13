with s as (
    select period,
           sum(case when stage in (1, 2) then ecl_amount else 0 end) as e12,
           sum(case when floor_excluded = false then outstanding_balance else 0 end) as base,
           sum(case when stage = 3 then ecl_amount else 0 end) as e3
    from {{ ref('snapshot') }}
    group by period
),
g as (
    select period, sum(case when account = 'REG_RESERVE' then amount else 0 end) as rr
    from {{ ref('gl') }}
    group by period
)
select coalesce(s.period, g.period) as period
from s full join g on s.period = g.period
where round(coalesce(s.e12, 0) + coalesce(g.rr, 0), 2)
    < round(0.01 * (coalesce(s.base, 0) - coalesce(s.e3, 0)), 2)
