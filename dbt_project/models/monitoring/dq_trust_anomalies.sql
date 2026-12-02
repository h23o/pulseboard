/*
dq_trust_anomalies – Trust-months that break from the trust's own history.

Grain:   One row per (month_date, org_code, anomaly_type).
Source:  {{ ref('fct_ae_performance') }}

anomaly_type
  attendance_drop     total attendances ≥ dq_trust_drop_ratio below the trust's
                      baseline (mean of its previous dq_baseline_months reported
                      months) – e.g. a partial submission or a site closure
  attendance_spike    ≥ dq_trust_spike_ratio above baseline – e.g. a merger, or
                      a double-counted file
  performance_swing   4-hour % moves ≥ dq_pct_swing_points from baseline – the
                      classic symptom of an over/within mix-up in a new era
  missing_from_month  trust reported in the previous reported month but not in
                      this one (merger, closure, or a dropped row)

Baselines need ≥ dq_min_baseline_months prior months and (for volume) a mean
of ≥ dq_min_baseline_attendances, so new or tiny units don't flood the table.
"Months" are the trust's reported months, so a trust with gaps has a baseline
that spans further back in time.

This is a full history: real events (e.g. the April 2020 COVID drop) appear
here alongside data problems. Use it to investigate, filtering by month.
*/

with

fct as (

    select month_date, org_code, trust_name, total_attendances, pct_within_4hrs
    from {{ ref('fct_ae_performance') }}

),

baselined as (

    select
        *,
        avg(total_attendances) over w   as baseline_attendances,
        avg(pct_within_4hrs)   over w   as baseline_4hr_pct,
        count(*)               over w   as baseline_months
    from fct
    window w as (
        partition by org_code
        order by month_date
        rows between {{ var('dq_baseline_months') }} preceding and 1 preceding
    )

),

volume as (

    select
        month_date,
        org_code,
        trust_name,
        case
            when total_attendances < baseline_attendances * (1 - {{ var('dq_trust_drop_ratio') }})
                then 'attendance_drop'
            else 'attendance_spike'
        end                                             as anomaly_type,
        total_attendances::numeric                      as observed_value,
        round(baseline_attendances, 1)                  as baseline_value,
        baseline_months
    from baselined
    where baseline_months      >= {{ var('dq_min_baseline_months') }}
      and baseline_attendances >= {{ var('dq_min_baseline_attendances') }}
      and (
            total_attendances < baseline_attendances * (1 - {{ var('dq_trust_drop_ratio') }})
         or total_attendances > baseline_attendances * (1 + {{ var('dq_trust_spike_ratio') }})
      )

),

performance as (

    select
        month_date,
        org_code,
        trust_name,
        'performance_swing'                             as anomaly_type,
        pct_within_4hrs                                 as observed_value,
        round(baseline_4hr_pct, 2)                      as baseline_value,
        baseline_months
    from baselined
    where baseline_months >= {{ var('dq_min_baseline_months') }}
      and pct_within_4hrs is not null
      and baseline_4hr_pct is not null
      and abs(pct_within_4hrs - baseline_4hr_pct) >= {{ var('dq_pct_swing_points') }}

),

months as (

    select
        month_date,
        lag(month_date) over (order by month_date)      as prev_month_date
    from (select distinct month_date from fct) d

),

missing as (

    select
        m.month_date,
        p.org_code,
        p.trust_name,
        'missing_from_month'                            as anomaly_type,
        null::numeric                                   as observed_value,
        p.total_attendances::numeric                    as baseline_value,
        1::bigint                                       as baseline_months
    from months m
    join fct p
        on p.month_date = m.prev_month_date
    left join fct c
        on c.month_date = m.month_date
       and c.org_code   = p.org_code
    where c.org_code is null

),

unioned as (

    select * from volume
    union all
    select * from performance
    union all
    select * from missing

)

select
    month_date,
    org_code,
    trust_name,
    anomaly_type,
    observed_value,
    baseline_value,
    case
        when anomaly_type = 'performance_swing'
            then round(observed_value - baseline_value, 2)
        else round({{ safe_divide('observed_value - baseline_value', 'baseline_value', scale=100) }}, 1)
    end                                                 as change,
    case
        when anomaly_type = 'performance_swing' then 'percentage_points'
        else 'percent'
    end                                                 as change_unit,
    baseline_months

from unioned
