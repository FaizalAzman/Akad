select period, stage
from {{ ref('movement') }}
group by period, stage
having round(sum(case when line <> 'closing' then amount else 0 end), 2)
    <> round(sum(case when line = 'closing' then amount else 0 end), 2)
