/*
Error if the most recent loader run met a file whose header layout matches no
known era. The loader already fails that file (SchemaDriftError); this makes
the drift visible in dbt's results and ops.dbt_results as well.
*/
with latest_run as (
    select run_id
    from {{ source('ops', 'pipeline_runs') }}
    order by started_at desc
    limit 1
)

select f.source_file, f.header_fingerprint, f.unmapped_columns, f.error
from {{ source('ops', 'file_loads') }} f
join latest_run using (run_id)
where f.era = 'unknown'
