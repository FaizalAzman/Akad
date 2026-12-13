with u as (
    select s.facility_id, s.period, min(r.due_date) as d0
    from {{ ref('snapshot') }} s
    join {{ ref('repayment') }} r
      on r.facility_id = s.facility_id and r.due_date <= last_day(s.period)
    where r.paid_date is null
       or r.paid_date > last_day(s.period)
       or round(r.amount_paid, 2) < round(r.amount_due, 2)
    group by s.facility_id, s.period
),
m as (
    select facility_id, min(moratorium_start) as ms, max(moratorium_end) as me
    from {{ ref('restructuring') }}
    where moratorium_start is not null
    group by facility_id
)
select distinct s.facility_id, s.period
from {{ ref('snapshot') }} s
join m on m.facility_id = s.facility_id
left join u on u.facility_id = s.facility_id and u.period = s.period
where s.dpd is distinct from case
    when u.d0 is null then 0
    else (last_day(s.period) - u.d0)
       - greatest(0, 1 + least(m.me, last_day(s.period)) - greatest(m.ms, u.d0 + 1))
  end
