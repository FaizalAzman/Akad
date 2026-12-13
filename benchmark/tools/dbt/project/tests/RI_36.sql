with u as (
    select s.facility_id, s.period, min(r.due_date) as d0
    from {{ ref('snapshot') }} s
    join {{ ref('repayment') }} r
      on r.facility_id = s.facility_id and r.due_date <= last_day(s.period)
    where r.paid_date is null
       or r.paid_date > last_day(s.period)
       or round(r.amount_paid, 2) < round(r.amount_due, 2)
    group by s.facility_id, s.period
)
select distinct s.facility_id, s.period
from {{ ref('snapshot') }} s
left join u on u.facility_id = s.facility_id and u.period = s.period
where not exists (
      select 1
      from {{ ref('restructuring') }} m
      where m.facility_id = s.facility_id and m.moratorium_start is not null
  )
  and s.dpd is distinct from coalesce(last_day(s.period) - u.d0, 0)
