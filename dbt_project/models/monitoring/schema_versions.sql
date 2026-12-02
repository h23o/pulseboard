/*
schema_versions – Registry of every distinct NHS header layout seen.

Grain:   One row per header_fingerprint (a hash of the raw header row).
Source:  ops.file_loads

A new row here means NHS England published a file with a header layout the
pipeline had not seen before. If its era is 'unknown' (or its files failed
with SchemaDriftError) the alias map needs extending – see
docs/schema-evolution.md. Covers files processed since run metadata was
introduced; reload the archive into a fresh database to backfill.
*/

{{ config(materialized='view') }}

with

seen as (

    select *
    from {{ source('ops', 'file_loads') }}
    where header_fingerprint is not null

)

select
    header_fingerprint,
    -- Latest classification: a layout that was 'unknown' becomes e.g.
    -- 'era4' once aliases are added and its files are reloaded.
    (array_agg(era order by processed_at desc))[1]              as era,
    count(distinct source_file)                                 as files,
    (array_agg(source_file order by processed_at))[1]           as first_file,
    min(processed_at)                                           as first_seen_at,
    max(processed_at)                                           as last_seen_at,
    count(*) filter (where status = 'failed')                   as failed_loads,
    (array_agg(unmapped_columns order by processed_at desc))[1] as unmapped_columns
from seen
group by header_fingerprint
