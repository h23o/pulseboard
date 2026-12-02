/*
Warn if the latest month has noticeably fewer trusts than the month before
(var dq_trust_coverage_min_ratio). Usually a partial NHS publication or rows
dropped during normalisation. Recorded in ops.dbt_results on every run.
*/
{{ config(severity='warn') }}

select month_date, trusts_reporting, prev_trusts_reporting, trusts_missing, trust_coverage_ratio
from {{ ref('dq_monthly_metrics') }}
where is_latest_month
  and is_trust_coverage_drop
