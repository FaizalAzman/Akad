select period
from {{ ref('gl') }}
group by period
having round(sum(case when account in ('ECL_S1', 'ECL_S2', 'REG_RESERVE')
                      then amount else 0 end), 2)
     < round(0.01 * (sum(case when account = 'FLOOR_BASE' then amount else 0 end)
                   - sum(case when account = 'ECL_S3' then amount else 0 end)), 2)
