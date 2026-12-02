/*
Run-history hooks.

require_ops_schema (on-run-start)
    Fails fast with a clear message if the ops tables have not been created
    yet (they are defined once, in docker/init.sql, and applied by the loader).

log_dbt_results (on-run-end)
    Appends one row per executed node to ops.dbt_results, tagged with
    PIPELINE_RUN_ID (shared with the Python loader's ops.pipeline_runs) so a
    single pipeline run can be traced from ingestion through every dbt test.
    Warn-level data-quality tests are recorded too, which is what makes drift
    visible over time rather than only in one run's console output.
*/

{% macro require_ops_schema() %}
    {% if execute %}
        {% set rel = adapter.get_relation(database=target.database, schema='ops', identifier='dbt_results') %}
        {% if rel is none %}
            {{ exceptions.raise_compiler_error(
                "Table ops.dbt_results does not exist. Bootstrap the database first: "
                ~ "`python ingestion/load_raw.py --init-db` (or `make db-init`)."
            ) }}
        {% endif %}
    {% endif %}
    select 1
{% endmacro %}


{% macro pb_sql_str(value, max_len=2000) -%}
    {%- if value is none or value is not defined -%}
        null
    {%- else -%}
        '{{ (value | string)[:max_len] | replace("'", "''") }}'
    {%- endif -%}
{%- endmacro %}


{% macro log_dbt_results(results) %}
    {% if execute and results and flags.WHICH in ['build', 'run', 'test', 'seed', 'snapshot'] %}
        {% set pipeline_run_id = env_var('PIPELINE_RUN_ID', invocation_id) %}
        {% set rows = [] %}
        {% for r in results %}
            {% set failures = r.failures if (r.failures is defined and r.failures is not none) else none %}
            {% do rows.append(
                "("
                ~ pb_sql_str(pipeline_run_id) ~ ", "
                ~ pb_sql_str(invocation_id) ~ ", "
                ~ pb_sql_str(flags.WHICH) ~ ", "
                ~ pb_sql_str(run_started_at.isoformat()) ~ "::timestamptz, "
                ~ pb_sql_str(r.node.unique_id) ~ ", "
                ~ pb_sql_str(r.node.resource_type) ~ ", "
                ~ pb_sql_str(r.node.name) ~ ", "
                ~ pb_sql_str(r.status) ~ ", "
                ~ (failures if failures is not none else 'null') ~ ", "
                ~ (r.execution_time | round(3)) ~ ", "
                ~ pb_sql_str(r.message) ~ ")"
            ) %}
        {% endfor %}
        insert into ops.dbt_results
            (pipeline_run_id, invocation_id, command, run_started_at, unique_id,
             resource_type, name, status, failures, execution_time_s, message)
        values
            {{ rows | join(",\n            ") }}
    {% else %}
        select 1
    {% endif %}
{% endmacro %}
