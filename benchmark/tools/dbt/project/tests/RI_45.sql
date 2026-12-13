select s.facility_id, s.period
from {{ ref('snapshot') }} s
join {{ ref('snapshot') }} h
  on h.facility_id = s.facility_id
 and h.period between cast(s.period - interval 6 month as date) and s.period
where s.moratorium_flag = true
  and h.moratorium_flag = true
group by s.facility_id, s.period
having count(distinct h.period) = 7
