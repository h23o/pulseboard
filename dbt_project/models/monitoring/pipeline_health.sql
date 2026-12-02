/*
pipeline_health – One row per pipeline run: ingestion outcome + dbt outcome.

Grain:    One row per pipeline_run_id (PIPELINE_RUN_ID, e.g. gh-<run>-<attempt>;
          for local runs the loader and dbt each fall back to their own id).
Sources:  ops.pipeline_runs, ops.file_loads, ops.dbt_results

A view, so it always includes the dbt results of the run that built it
(those are written by on-run-end, after models build).

overall_status
  failed   loader failed/crashed, a model errored, or an error-severity test failed
  warn     everything ran, but at least one warn-severity test fired
  running  loader row never closed (job killed mid-run)
  success  otherwise
*/

{{ config(materialized='view') }}

with

loader as (

    select
        pipeline_run_id,
        min(started_at)                                         as started_at,
        max(finished_at)                                        as loader_finished_at,
        count(*)                                                as loader_invocations,
        bool_or(status = 'failed')                              as loader_failed,
        bool_or(status = 'running')                             as loader_running,
        max(trigger)                                            as trigger,
        max(git_sha)                                            as git_sha,
        sum(files_loaded)                                       as files_loaded,
        sum(rows_inserted)                                      as rows_inserted,
        sum(failure_count)                                      as loader_failures,
        string_agg(error, ' | ')                                as loader_error
    from {{ source('ops', 'pipeline_runs') }}
    group by pipeline_run_id

),

files as (

    select
        r.pipeline_run_id,
        count(*) filter (where f.status = 'loaded')             as files_new,
        count(*) filter (where f.era = 'unknown')               as files_unknown_era,
        string_agg(distinct f.era, ', ')
            filter (where f.status = 'loaded')                  as eras_loaded
    from {{ source('ops', 'file_loads') }} f
    join {{ source('ops', 'pipeline_runs') }} r using (run_id)
    group by r.pipeline_run_id

),

dbt as (

    select
        pipeline_run_id,
        min(run_started_at)                                     as dbt_started_at,
        max(recorded_at)                                        as dbt_finished_at,
        count(*) filter (where resource_type = 'model' and status = 'success') as models_built,
        count(*) filter (where resource_type = 'model' and status = 'error')   as models_errored,
        count(*) filter (where resource_type = 'test'  and status = 'pass')    as tests_passed,
        count(*) filter (where resource_type = 'test'  and status = 'warn')    as tests_warned,
        count(*) filter (where resource_type = 'test'  and status in ('fail', 'error')) as tests_failed,
        string_agg(name, ', ' order by name)
            filter (where resource_type = 'test' and status <> 'pass')          as tests_not_passing
    from {{ source('ops', 'dbt_results') }}
    group by pipeline_run_id

)

select
    pipeline_run_id,
    coalesce(l.started_at, d.dbt_started_at)                    as started_at,
    greatest(l.loader_finished_at, d.dbt_finished_at)           as finished_at,
    l.trigger,
    l.git_sha,

    case
        when coalesce(l.loader_failed, false)
          or coalesce(d.models_errored, 0) > 0
          or coalesce(d.tests_failed, 0) > 0                    then 'failed'
        when coalesce(l.loader_running, false)                  then 'running'
        when coalesce(d.tests_warned, 0) > 0                    then 'warn'
        else 'success'
    end                                                         as overall_status,

    -- Ingestion
    l.loader_invocations,
    l.files_loaded,
    l.rows_inserted,
    f.eras_loaded,
    coalesce(f.files_unknown_era, 0)                            as files_unknown_era,
    l.loader_failures,
    l.loader_error,

    -- dbt
    d.models_built,
    d.models_errored,
    d.tests_passed,
    d.tests_warned,
    d.tests_failed,
    d.tests_not_passing

from loader l
full outer join dbt d using (pipeline_run_id)
left join files f using (pipeline_run_id)
