/*
Warn if national attendances in the latest month are a statistical outlier
against the trailing 12 reported months (var dq_attendance_z_threshold).
*/
{{ config(severity='warn') }}

select month_date, total_attendances, trailing_12m_avg_attendances, attendances_zscore
from {{ ref('dq_monthly_metrics') }}
where is_latest_month
  and is_attendance_anomaly
