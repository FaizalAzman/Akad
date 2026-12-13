select distinct p.facility_id, cast(p.period + interval 1 month as date) as period
from {{ ref('snapshot') }} p
where p.outstanding_balance > 0
  and p.status = 'active'
  and p.period + interval 1 month <= (select max(period) from {{ ref('snapshot') }})
  and not exists (
      select 1
      from {{ ref('snapshot') }} n
      where n.facility_id = p.facility_id
        and n.period = cast(p.period + interval 1 month as date)
  )
