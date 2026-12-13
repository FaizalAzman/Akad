with c as (
    select s.facility_id, s.period
    from {{ ref('snapshot') }} s
    join {{ ref('snapshot') }} p
      on p.facility_id = s.facility_id and p.period = cast(s.period - interval 1 month as date)
    where p.impaired_flag = true
      and s.impaired_flag = false
      and s.rr_flag = true
      and s.period >= (select min(period) from {{ ref('snapshot') }}) + interval 5 month
)
select c.facility_id, c.period
from c
left join {{ ref('snapshot') }} h
  on h.facility_id = c.facility_id
 and h.period between cast(c.period - interval 5 month as date) and c.period
 and h.period_paid_in_full = true
 and h.on_revised_terms = true
group by c.facility_id, c.period
having count(distinct h.period) < 6
