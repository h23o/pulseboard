/*
Warn if one or more calendar months are missing between the latest month and
the previous one, i.e. an NHS release was skipped or failed to load.
*/
{{ config(severity='warn') }}

select month_date, prev_month_date, months_since_prev
from {{ ref('dq_monthly_metrics') }}
where is_latest_month
  and is_month_gap
