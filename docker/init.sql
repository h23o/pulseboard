-- PulseBoard database initialisation
-- Creates schemas, the raw landing table and the ops run-metadata tables.
--
-- Every statement is idempotent (IF NOT EXISTS): Docker runs this on first
-- container start, and ingestion/load_raw.py re-applies it on every run so
-- existing and hosted databases pick up new tables automatically.
-- Keep it free of percent signs (it is executed through psycopg2).

-- ── Schemas ────────────────────────────────────────────────────────────────
CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS staging;
CREATE SCHEMA IF NOT EXISTS marts;
CREATE SCHEMA IF NOT EXISTS ops;         -- pipeline run metadata (append-only)

-- ── Raw layer ──────────────────────────────────────────────────────────────
-- Append-only landing table for NHS A&E CSV data.
-- All values stored as TEXT; dbt staging models cast + clean them.
CREATE TABLE IF NOT EXISTS raw.ae_attendances (
    _ingested_at    TIMESTAMPTZ DEFAULT NOW(),
    _source_file    TEXT,
    period          TEXT,
    org_code        TEXT,
    org_name        TEXT,
    type1_att       TEXT,
    type1_4hr       TEXT,
    type2_att       TEXT,
    type2_4hr       TEXT,
    other_att       TEXT,
    other_4hr       TEXT
);

CREATE INDEX IF NOT EXISTS idx_raw_ae_period ON raw.ae_attendances(period);
CREATE INDEX IF NOT EXISTS idx_raw_ae_org    ON raw.ae_attendances(org_code);
CREATE INDEX IF NOT EXISTS idx_raw_ae_source ON raw.ae_attendances(_source_file);

-- ── Ops layer: pipeline run metadata ───────────────────────────────────────
-- Append-only history of every pipeline run, so pipeline health and data
-- drift can be inspected over time rather than only in a single run's logs.
-- dbt models in the monitoring schema read these (see docs/data-quality.md).

-- One row per ingestion run (written by ingestion/load_raw.py).
CREATE TABLE IF NOT EXISTS ops.pipeline_runs (
    run_id            TEXT PRIMARY KEY,           -- unique per loader invocation
    pipeline_run_id   TEXT NOT NULL,              -- shared with dbt (PIPELINE_RUN_ID)
    started_at        TIMESTAMPTZ NOT NULL,
    finished_at       TIMESTAMPTZ,
    status            TEXT NOT NULL,              -- running | success | failed
    mode              TEXT NOT NULL,              -- crawl | local
    trigger           TEXT,                       -- schedule | push | workflow_dispatch | local
    git_sha           TEXT,
    files_seen        INTEGER,
    files_loaded      INTEGER,
    files_skipped     INTEGER,
    rows_inserted     INTEGER,
    failure_count     INTEGER,
    failures          JSONB,
    error             TEXT                        -- set if the run crashed
);

-- One row per file processed in a run (written by ingestion/load_raw.py).
CREATE TABLE IF NOT EXISTS ops.file_loads (
    run_id              TEXT NOT NULL REFERENCES ops.pipeline_runs(run_id),
    source_file         TEXT NOT NULL,
    processed_at        TIMESTAMPTZ NOT NULL,
    status              TEXT NOT NULL,            -- loaded | already_loaded | empty | failed | download_failed
    era                 TEXT,                     -- era1 | era2 | era3 | unknown
    header_fingerprint  TEXT,                     -- changes when NHS changes the header row
    unmapped_columns    JSONB,                    -- source headers ignored by the alias map
    rows_read           INTEGER,
    rows_dropped        INTEGER,                  -- header / total / blank rows removed
    rows_loaded         INTEGER,
    trusts              INTEGER,
    total_attendances   BIGINT,
    periods             TEXT,
    error               TEXT
);

-- One row per dbt node per invocation (written by the on-run-end hook in
-- dbt_project/macros/log_dbt_results.sql).
CREATE TABLE IF NOT EXISTS ops.dbt_results (
    pipeline_run_id   TEXT NOT NULL,
    invocation_id     TEXT NOT NULL,
    command           TEXT,
    run_started_at    TIMESTAMPTZ,
    recorded_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    unique_id         TEXT NOT NULL,
    resource_type     TEXT,                       -- model | test | seed | snapshot
    name              TEXT,
    status            TEXT,                       -- success | pass | warn | fail | error | skipped
    failures          INTEGER,
    execution_time_s  NUMERIC,
    message           TEXT
);

CREATE INDEX IF NOT EXISTS idx_ops_runs_started  ON ops.pipeline_runs(started_at);
CREATE INDEX IF NOT EXISTS idx_ops_files_run     ON ops.file_loads(run_id);
CREATE INDEX IF NOT EXISTS idx_ops_files_source  ON ops.file_loads(source_file);
CREATE INDEX IF NOT EXISTS idx_ops_dbt_run       ON ops.dbt_results(pipeline_run_id);
