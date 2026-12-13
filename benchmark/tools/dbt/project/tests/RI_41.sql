select distinct s.facility_id, s.period
from {{ ref('snapshot') }} s
join {{ ref('snapshot') }} p
  on p.facility_id = s.facility_id and p.period = cast(s.period - interval 1 month as date)
where p.impaired_flag = true
  and s.impaired_flag is not true
  and exists (
      select 1
      from {{ ref('restructuring') }} r
      where r.facility_id = s.facility_id and date_trunc('month', r.event_date) = s.period
  )
