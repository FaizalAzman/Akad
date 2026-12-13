select distinct s.facility_id, s.period
from {{ ref('snapshot') }} s
where s.rr_flag = true
  and not exists (
      select 1
      from {{ ref('restructuring') }} r
      where r.facility_id = s.facility_id
        and r.event_date <= last_day(s.period)
  )
