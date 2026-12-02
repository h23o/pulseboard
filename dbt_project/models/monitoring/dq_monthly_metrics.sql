/*
dq_monthly_metrics – National data-quality and drift metrics per data month.

Grain:   One row per month_date present in fct_ae_performance.
Source:  {{ ref('fct_ae_performance') }}

Answers "does this month look like the months before it?":
  * coverage   – trusts reporting, trusts that vanished / appeared vs the
                 previous reported month, gaps between reported months
  * volume     – national attendances, month-on-month change, z-score vs
                 the trailing 12 reported months
  * completeness – trust rows with no computable 4-hour %

Flags are thresholded by vars in dbt_project.yml.  The singular tests in
tests/monitoring/ apply them to the latest month at warn severity, so each
run's verdict is recorded in ops.dbt_results.
*/

with

fct as (

    select * from {{ ref('fct_ae_performance') }}

),

monthly as (

    select
        month_date,
        count(*)                                                as trusts_reporting,
        sum(total_attendances)                                  as total_attendances,
        sum(total_within_4hr)                                   as total_within_4hr,
        count(*) filter (where pct_within_4hrs is null)         as trusts_without_4hr_pct
    from fct
    group by month_date

),

months as (

    select
        month_date,
        lag(month_date) over (order by month_date)              as prev_month_date
    from monthly

),

presence as (

    select distinct month_date, org_code from fct

),

-- Trusts present in the previous reported month but absent in this one
vanished as (

    select m.month_date, count(*) as trusts_missing
    from months m
    join presence p
        on p.month_date = m.prev_month_date
    left join presence c
        on c.month_date = m.month_date
       and c.org_code   = p.org_code
    where c.org_code is null
    group by m.month_date

),

-- Trusts present in this month but absent in the previous reported one
appeared as (

    select m.month_date, count(*) as trusts_new
    from months m
    join presence c
        on c.month_date = m.month_date
    left join presence p
        on p.month_date = m.prev_month_date
       and p.org_code   = c.org_code
    where m.prev_month_date is not null
      and p.org_code is null
    group by m.month_date

),

trended as (

    select
        mo.*,
        m.prev_month_date,

        (date_part('year',  mo.month_date) - date_part('year',  m.prev_month_date)) * 12
          + (date_part('month', mo.month_date) - date_part('month', m.prev_month_date))
                                                                as months_since_prev,

        lag(mo.trusts_reporting)  over (order by mo.month_date) as prev_trusts_reporting,
        lag(mo.total_attendances) over (order by mo.month_date) as prev_total_attendances,

        avg(mo.total_attendances)         over w12              as trailing_12m_avg_attendances,
        stddev_samp(mo.total_attendances) over w12              as trailing_12m_stddev_attendances,
        count(*)                          over w12              as trailing_months

    from monthly mo
    join months m using (month_date)
    window w12 as (order by mo.month_date rows between 12 preceding and 1 preceding)

),

scored as (

    select
        t.*,
        coalesce(v.trusts_missing, 0)                           as trusts_missing,
        coalesce(a.trusts_new, 0)                               as trusts_new,

        round({{ safe_divide('t.total_attendances - t.prev_total_attendances',
                             't.prev_total_attendances', scale=100) }}, 2)
                                                                as attendances_mom_pct,

        round({{ safe_divide('t.total_attendances - t.trailing_12m_avg_attendances',
                             't.trailing_12m_stddev_attendances') }}, 2)
                                                                as attendances_zscore,

        round({{ safe_divide('t.trusts_reporting', 't.prev_trusts_reporting') }}, 3)
                                                                as trust_coverage_ratio,

        round({{ safe_divide('t.total_within_4hr', 't.total_attendances', scale=100) }}, 2)
                                                                as national_4hr_pct_weighted

    from trended t
    left join vanished v using (month_date)
    left join appeared a using (month_date)

)

select
    month_date,
    prev_month_date,
    months_since_prev::integer                                  as months_since_prev,

    -- Coverage
    trusts_reporting,
    prev_trusts_reporting,
    trusts_missing,
    trusts_new,
    trust_coverage_ratio,
    trusts_without_4hr_pct,

    -- Volume
    total_attendances,
    prev_total_attendances,
    attendances_mom_pct,
    round(trailing_12m_avg_attendances, 0)                      as trailing_12m_avg_attendances,
    attendances_zscore,
    trailing_months,
    national_4hr_pct_weighted,

    -- Flags
    coalesce(months_since_prev > 1, false)                      as is_month_gap,
    coalesce(trust_coverage_ratio < {{ var('dq_trust_coverage_min_ratio') }}, false)
                                                                as is_trust_coverage_drop,
    coalesce(
        trailing_months >= {{ var('dq_min_trailing_months') }}
        and abs(attendances_zscore) > {{ var('dq_attendance_z_threshold') }},
        false
    )                                                           as is_attendance_anomaly,
    month_date = max(month_date) over ()                        as is_latest_month

from scored
