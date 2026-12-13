with m as (
    select period, stage,
           sum(case when line = 'opening' then amount else 0 end) as o,
           sum(case when line = 'closing' then amount else 0 end) as c
    from {{ ref('movement') }}
    group by period, stage
)
select cur.stage, cur.period
from m cur
join m prev
  on prev.stage = cur.stage and prev.period = cast(cur.period - interval 1 month as date)
where round(cur.o, 2) <> round(prev.c, 2)
