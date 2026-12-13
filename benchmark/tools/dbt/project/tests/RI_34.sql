select distinct s.facility_id, s.period
from {{ ref('snapshot') }} s
where s.stage >= 2
  and s.ccris_rr_flag is not true
  and exists (
      select 1
      from {{ ref('restructuring') }} r
      where r.facility_id = s.facility_id
        and date_trunc('month', r.event_date) = s.period
        and r.moratorium_only = false
        and r.akpk_flag = false
        and not (s.segment = 'retail' and r.retail_rate_increase_rm < 50)
  )
