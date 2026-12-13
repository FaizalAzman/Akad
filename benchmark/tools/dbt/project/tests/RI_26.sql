select period
from {{ ref('movement') }}
where stage in (1, 2, 3) and line in ('transfer_in', 'transfer_out')
group by period
having round(sum(amount), 2) <> 0
