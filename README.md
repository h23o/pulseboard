# PulseBoard

[![CI](https://github.com/h23o/pulseboard/actions/workflows/ci.yml/badge.svg)](https://github.com/h23o/pulseboard/actions/workflows/ci.yml)
[![Data pipeline](https://github.com/h23o/pulseboard/actions/workflows/pipeline.yml/badge.svg)](https://github.com/h23o/pulseboard/actions/workflows/pipeline.yml)

NHS A&E 4-hour performance analytics pipeline and dashboard. Ingests every monthly
CSV published by NHS England (2015 – present), transforms it through a dbt model
layer, and serves it from a Next.js server-component dashboard with direct PostgreSQL
queries — no API layer, no caching indirection. A scheduled GitHub Actions
workflow keeps the data current (crawl → load new files → `dbt build`), and every
push runs the loader and dbt models against a real PostgreSQL in CI. Every run
is recorded (run metadata, per-file schema fingerprints, every dbt test result),
and dbt monitoring models track drift such as missing trusts and sudden drops in
attendances over time.

- [docs/schema-evolution.md](docs/schema-evolution.md): how three incompatible NHS
  CSV eras are mapped to one schema, tested, and guarded against the next change
- [docs/data-quality.md](docs/data-quality.md): run history, drift metrics and
  anomaly detection, with example queries

---

## Architecture

```
┌──────────────────────────────────────────────────────────────────────────┐
│                           NHS England website                            │
│          /statistics/ae-waiting-times-and-activity/                      │
│                         (97 CSV files, 2015–2026)                        │
└─────────────────────────────────┬────────────────────────────────────────┘
                                  │  HTTP (polite 300 ms delay)
                                  ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  Python ingestion layer  (ingestion/)                                    │
│                                                                          │
│  fetch_nhs.py   ── two-level crawl: landing page → year sub-pages → CSV │
│  normalise.py   ── era detection + column alias mapping + over→within    │
│  load_raw.py    ── idempotent upsert into raw.ae_attendances             │
└─────────────────────────────────┬────────────────────────────────────────┘
                                  │  SQLAlchemy / psycopg2
                                  ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  PostgreSQL 15  (Docker)                                                 │
│                                                                          │
│  raw.ae_attendances          append-only, TEXT columns, audit fields     │
│  staging.stg_ae_attendances  dbt view – date parsing, casts, dedup      │
│  marts.fct_ae_performance    dbt table – KPIs, bands, window functions   │
│  ops.*                       append-only run / file / dbt-test history   │
│  monitoring.*                dbt – drift metrics, anomalies, run health  │
└─────────────────────────────────┬────────────────────────────────────────┘
                                  │  postgres npm (tagged-template SQL)
                                  ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  Next.js 14 dashboard  (frontend/)                                       │
│                                                                          │
│  /            server component – national KPIs, 36-month trend, table   │
│  /trust/[code]  server component – per-trust trend vs national average   │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## Pipeline flow

```
fetch_nhs.py
  │
  ├─ GET /ae-waiting-times-and-activity/          ← landing page
  │
  ├─ find <a href> matching year-page regex
  │     ae-attendances-and-emergency-admissions-2025-26
  │     ae-attendances-and-emergency-admissions-2024-25  …×9 years
  │
  ├─ GET each year sub-page
  │     find <a href> ending .csv
  │
  └─ download any CSV not already in data/raw/    ← idempotent

normalise.py  (per file)
  │
  ├─ try UTF-8, fallback latin-1                  ← older files use ISO-8859-1
  │
  ├─ lowercase + strip all column names
  │
  ├─ apply COLUMN_ALIASES dict                    ← maps ~50 header variants
  │     → {period, org_code, org_name,
  │         type1_att, type1_4hr,
  │         type2_att, type2_4hr,
  │         other_att, other_4hr}
  │
  ├─ detect CSV era by presence of *_over4hr cols
  │     Era 2/3 → type1_4hr = type1_att − type1_over4hr
  │
  ├─ drop header rows (org_code ∈ {'ORG CODE','CODE','ORGCODE'})
  │
  └─ return 9-column DataFrame

load_raw.py
  │
  ├─ check raw.ae_attendances for _source_file    ← skip if already loaded
  │
  └─ df.to_sql('ae_attendances', schema='raw', if_exists='append')

dbt run
  │
  ├─ staging.stg_ae_attendances  (view)
  │     period → month_date (DATE)
  │       MSitAE-MARCH-2026 → 2026-03-01
  │       March 2019        → 2019-03-01
  │     NULLIF '-' ::integer for all numeric cols
  │     filter header rows
  │
  └─ marts.fct_ae_performance  (table)
       total_attendances    = type1 + type2 + other
       pct_within_4hrs      = safe_divide(within, total) × 100
       performance_band     = Target Met / Near Miss / Below Target
       national_avg_4hr_pct = AVG(pct) OVER (PARTITION BY month_date)
       rank_in_month        = RANK() OVER (PARTITION BY month_date
                                           ORDER BY pct DESC)
```

---

## Orchestration & CI/CD

Two GitHub Actions workflows. Both run the same entry points you run locally
(`load_raw.py`, `dbt build`), and `make pipeline` reproduces the scheduled run.

### Scheduled refresh — [`pipeline.yml`](.github/workflows/pipeline.yml)

```
cron 10:17 UTC daily  (or manual "Run workflow", optional --full-refresh)
  │
  ├─ preflight          skip with a warning if DB secrets aren't configured
  ├─ load_raw --init-db apply init.sql (idempotent); bootstraps raw + ops tables
  ├─ load_raw.py        crawl NHS → download only new files → load → ops.* run log
  ├─ dbt build          models + all data tests (runs even if one file failed)
  ├─ dbt source freshness   warn 35 days / error 90 days since last new load
  └─ upload run_results.json, manifest.json, dbt.log
```

NHS England publishes monthly A&E figures on the second Thursday of the month at
09:30 UK time, so a daily run picks up a release the same day. On other days the
run costs about 10 page requests: `load_raw.py` asks the database which files are
already loaded and passes that list to the scraper, so a fresh runner with an
empty `data/raw/` downloads only new files, not the full archive.

How the run fails, so that problems show up instead of passing silently:

| Situation | Result |
|---|---|
| A file fails to download, normalise or load | `load_raw.py` exits 1 and the job goes red; other files still load and `dbt build` still runs |
| The NHS page layout changes and the crawl finds 0 CSV links | `NoCsvLinksFound` is raised and the job goes red |
| NHS changes the CSV header layout | `SchemaDriftError`: the file isn't loaded and the job goes red; the new layout appears in `monitoring.schema_versions` ([details](docs/schema-evolution.md)) |
| A trust disappears, or national volume is an outlier | Warn-level dbt test; the build passes but the warning is recorded in `ops.dbt_results` ([details](docs/data-quality.md)) |
| The crawl "works" but finds nothing new for months | `dbt source freshness` warns at 35 days and fails at 90 |
| A dbt data test fails (bad era conversion, duplicate trust-month) | `dbt build` goes red |
| A crash in the middle of loading a file | That file's insert is rolled back as one transaction, so the next run retries it |
| Two runs overlap | The `concurrency` group queues the second run; neither is cancelled mid-load |

**Setup:** add repository secrets `DB_HOST`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`
(optionally `DB_PORT`) for a hosted PostgreSQL such as Neon, Supabase or RDS. TLS
defaults to `PGSSLMODE=require`; set a repository *variable* `PGSSLMODE` to
change it. The first run backfills the whole archive. Point the dashboard's
`POSTGRES_URL` at the same database.

### Continuous integration — [`ci.yml`](.github/workflows/ci.yml)

Runs on every push to `main` and every pull request:

| Job | What it proves |
|---|---|
| **Python unit tests** | `pytest`: normalisation across all three CSV eras, link discovery, skipping already-loaded files, atomic downloads, loader idempotency and rollback, exit codes |
| **Load fixtures + dbt build** | Starts PostgreSQL 15 and applies `init.sql`. Loads [synthetic fixture CSVs](tests/fixtures/nhs_csv/) covering every era with the real loader, then runs it **again and asserts zero new rows**. Then runs `dbt build` (models and all tests) and `dbt source freshness`. Asserts the mart contents, the eras recorded in `ops.file_loads`, that the planted anomalies are detected (a missing trust and a ~65 % drop), and that the resulting warning is recorded in `ops.dbt_results` |
| **Frontend** | `npm ci`, `tsc --noEmit`, `next build` |

---

## Data quality & pipeline health over time

Checks in a single run catch bad rows. To see how the pipeline and the data
behave *over time*, every run also leaves a record:

| Table | Written by | One row per | Answers |
|---|---|---|---|
| `ops.pipeline_runs` | loader | run | Did it run, when, what loaded, why it failed |
| `ops.file_loads` | loader | file per run | Detected era, header fingerprint, ignored headers, rows dropped, trusts, attendances |
| `ops.dbt_results` | dbt `on-run-end` hook | model/test per invocation | Every test outcome, including warnings, over time |
| `monitoring.dq_monthly_metrics` | dbt | data month | Trusts missing / new, gaps, MoM change, z-score vs trailing 12 months |
| `monitoring.dq_trust_anomalies` | dbt | trust-month anomaly | Attendance drops / spikes, 4-hour swings, trusts missing from a month |
| `monitoring.pipeline_health` | dbt (view) | pipeline run | Loader + dbt outcome, `overall_status` success / warn / failed |
| `monitoring.schema_versions` | dbt (view) | header layout | Every NHS header layout ever seen, and whether it loaded |

Warn-level tests on the latest month (trust coverage, attendance outliers,
skipped months) don't block the build, but their outcome is kept in
`ops.dbt_results`. `make health` prints recent runs and the latest month's
metrics. Thresholds, queries and backfill notes are in
[docs/data-quality.md](docs/data-quality.md).

---

## Tech stack

| Layer | Technology |
|---|---|
| Ingestion | Python 3.12, requests, BeautifulSoup4, pandas |
| Database | PostgreSQL 15 (Docker) |
| Transformation | dbt-core 1.7, dbt-postgres, dbt-utils |
| Frontend | Next.js 14 (App Router), TypeScript, Tailwind CSS |
| Charts | Recharts (ComposedChart) |
| DB client | `postgres` npm package (tagged-template auto-parameterisation) |
| Testing | pytest, pytest-mock |
| Orchestration / CI | GitHub Actions (cron schedule + PR checks), PostgreSQL service container |

---

## Project structure

```
pulseboard/
├── .github/workflows/
│   ├── ci.yml                  Tests + fixture load + dbt build + frontend build
│   └── pipeline.yml            Scheduled daily ingest → dbt build → freshness
├── Makefile                    test / db-init / ingest / transform / pipeline / health
├── docs/
│   ├── schema-evolution.md     How the three NHS CSV eras are unified and tested
│   └── data-quality.md         Run history, drift metrics, anomaly detection
├── docker-compose.yml          PostgreSQL 15 container
├── docker/
│   └── init.sql                Schema creation (raw, staging, marts)
├── requirements.txt
├── .env.example
│
├── ingestion/
│   ├── config.py               NHS_BASE_URL, DB_URL, COLUMN_ALIASES
│   ├── fetch_nhs.py            Two-level NHS website scraper
│   ├── normalise.py            Era detection + column normalisation + drift guard
│   ├── load_raw.py             Idempotent loader → raw.ae_attendances
│   └── run_log.py              Run / file metadata → ops schema
│
├── dbt_project/
│   ├── dbt_project.yml
│   ├── profiles.yml
│   ├── packages.yml            dbt-utils ≥1.1.0
│   ├── macros/
│   │   ├── safe_divide.sql
│   │   ├── generate_schema_name.sql
│   │   └── log_dbt_results.sql     on-run-end → ops.dbt_results
│   ├── models/
│   │   ├── staging/
│   │   │   ├── stg_ae_attendances.sql
│   │   │   └── stg_ae_attendances.yml
│   │   ├── marts/
│   │   │   ├── fct_ae_performance.sql
│   │   │   ├── dim_trusts.sql
│   │   │   └── dim_dates.sql
│   │   └── monitoring/             Drift metrics, anomalies, run health
│   │       ├── dq_monthly_metrics.sql
│   │       ├── dq_trust_anomalies.sql
│   │       ├── pipeline_health.sql
│   │       └── schema_versions.sql
│   └── tests/
│       ├── assert_4hr_rate_between_0_100.sql
│       └── monitoring/             Warn-level drift tests on the latest month
│
├── tests/
│   ├── conftest.py
│   ├── test_ingestion.py       Normalisation unit tests
│   ├── test_pipeline.py        Scraper + loader orchestration tests
│   ├── test_schema_evolution.py  Era-mapping contract + cross-era equivalence
│   └── fixtures/nhs_csv/       Synthetic CSVs (all 3 eras + an anomaly month) loaded by CI
│
└── frontend/
    ├── lib/
    │   └── db.ts               Typed DB client, all query functions
    ├── components/
    │   ├── KPICard/
    │   ├── TrendChart/         Recharts ComposedChart (bar + lines)
    │   ├── TrustTable/         Client-side sort, band pills
    │   └── FilterPanel/        Month + band dropdowns
    └── app/
        ├── page.tsx            National dashboard (server component)
        ├── DashboardClient.tsx Month URL param + band filter state
        ├── loading.tsx         Skeleton UI
        ├── error.tsx           DB connection error handling
        └── trust/[code]/
            └── page.tsx        Per-trust detail (server component)
```

---

## Screenshots

<img width="1857" height="919" alt="image" src="https://github.com/user-attachments/assets/61e75fd0-39e1-4b85-9d24-149b7cbc547f" />
<img width="1343" height="794" alt="image" src="https://github.com/user-attachments/assets/185fe04a-e8b2-4281-a168-b7a32ac5ec2d" />
<img width="1291" height="659" alt="image" src="https://github.com/user-attachments/assets/a827a4d0-38ee-442d-861a-733a73adb3e4" />
<img width="1342" height="796" alt="image" src="https://github.com/user-attachments/assets/5e46d89c-5edf-4b22-bed2-e59f476a281d" />



---

## Data quality problems solved

### Problem 1 — Three incompatible CSV schemas (2015–2026)

NHS England changed their column headers twice without versioning the files.

| Era | Years | 4-hr metric direction |
|---|---|---|
| 1 | 2015–2018 | "attendances **within** 4 hours" (successes) |
| 2 | 2018–2019 | "attendances **over** 4hrs" (failures) |
| 3 | 2019–now | "attendances **over** 4hrs" (failures), different wording |

`config.py` maps ~50 known column header variants to 6 canonical field names.
`normalise.py` detects Era 2/3 by the presence of `*_over4hr` columns after alias
mapping and converts in-place:

```python
type1_4hr = type1_att − type1_over4hr
```

All three eras produce an identical 9-column output before loading. A file
whose headers match no known era raises `SchemaDriftError` instead of loading
NULLs. The full mapping, where each concern is handled, how it's tested, and a
runbook for the next format change are in
**[docs/schema-evolution.md](docs/schema-evolution.md)**.

### Problem 2 — Two date string formats

```
MSitAE-MARCH-2026    ← current format (since ~2019)
March 2019           ← older monthly CSVs
```

`stg_ae_attendances.sql` handles both with a regex CASE expression:

```sql
case
    when period ~* '^MSitAE-[A-Z]+-[0-9]{4}$'
        then to_date(regexp_replace(period, '^MSitAE-', '', 'i'), 'MONTH-YYYY')
    when period ~* '^[A-Z]+ [0-9]{4}$'
        then to_date(period, 'Month YYYY')
    else null
end as month_date
```

Rows where parsing fails produce a NULL `month_date`, which is caught by a dbt
`not_null` test rather than silently producing wrong data.

### Problem 3 — Header rows embedded in data

Older files repeat the header row mid-file as a literal data row:

```
Org Code, Name, ...   ← appears again inside the data
```

`normalise.py` drops rows where `org_code` (after uppercasing) is in
`{'ORG CODE', 'CODE', 'ORGCODE'}` or is blank. The dbt staging model applies the
same filter as a second safety net.

### Problem 4 — Mixed character encodings

Files from 2015–2017 are encoded in ISO-8859-1 (latin-1). Trust names contain
characters outside ASCII (é, ü) that cause `UnicodeDecodeError` on UTF-8 read.

`normalise.py` tries UTF-8 first and falls back to latin-1:

```python
for enc in ("utf-8", "latin-1"):
    try:
        df = pd.read_csv(filepath, encoding=enc, ...)
        break
    except UnicodeDecodeError:
        continue
```

### Problem 5 — CSV links hidden behind year sub-pages

The A&E statistics landing page links to year-specific sub-pages
(`/ae-attendances-and-emergency-admissions-2025-26/`), not directly to CSVs.
A naive single-level crawl finds zero files.

`fetch_nhs.py` implements a two-level crawl: landing page → year sub-pages
(matched by regex) → CSV download links. 97 CSV files discovered across 9 year
pages.

---

## dbt test results

Core staging and mart tests (excerpt from before the monitoring layer was
added; `dbt build` now also runs the monitoring tests described in
[docs/data-quality.md](docs/data-quality.md)):

```
$ dbt test

Running with dbt=1.7.x
Found 4 models, 4 tests, 1 source

Concurrency: 4 threads

1 of 4 START test not_null_stg_ae_attendances_month_date ............. [RUN]
2 of 4 START test not_null_stg_ae_attendances_org_code ............... [RUN]
1 of 4 PASS  not_null_stg_ae_attendances_month_date .................. [PASS in 0.44s]
2 of 4 PASS  not_null_stg_ae_attendances_org_code .................... [PASS in 0.45s]
3 of 4 START test dbt_utils_unique_combination_of_columns ............ [RUN]
4 of 4 START test assert_4hr_rate_between_0_100 ...................... [RUN]
3 of 4 PASS  dbt_utils_unique_combination_of_columns ................. [PASS in 0.31s]
4 of 4 PASS  assert_4hr_rate_between_0_100 ........................... [PASS in 0.29s]

PASS=4  WARN=0  ERROR=0  SKIP=0  TOTAL=4
```

| Test | What it verifies |
|---|---|
| `not_null: month_date` | Every row has a parseable date — catches malformed period strings |
| `not_null: org_code` | Every row has an organisation code — catches header rows that slipped through |
| `unique_combination_of_columns(month_date, org_code)` | No duplicate trust-month records |
| `assert_4hr_rate_between_0_100` | `pct_within_4hrs` is always in [0, 100] — catches era-conversion errors |

---

## Ingestion test results

```
$ pytest tests/ -v

collected 36 items

tests/test_ingestion.py::test_dash_values_become_none                                    PASSED
tests/test_ingestion.py::test_header_rows_are_dropped                                    PASSED
tests/test_ingestion.py::test_column_aliases_era2_format                                 PASSED
tests/test_ingestion.py::test_column_aliases_era3_format                                 PASSED
tests/test_ingestion.py::test_latin1_encoding_does_not_crash                             PASSED
tests/test_ingestion.py::test_output_columns_are_complete                                PASSED
tests/test_pipeline.py::test_year_subpage_links_are_found_and_deduplicated               PASSED
tests/test_pipeline.py::test_csv_links_are_absolute_and_deduplicated                     PASSED
tests/test_pipeline.py::test_fetch_skips_files_already_loaded                            PASSED
tests/test_pipeline.py::test_fetch_records_failed_downloads                              PASSED
tests/test_pipeline.py::test_fetch_raises_when_no_csv_links                              PASSED
tests/test_pipeline.py::test_interrupted_download_leaves_no_partial_file                 PASSED
tests/test_pipeline.py::test_fixture_list_is_complete                                    PASSED
tests/test_pipeline.py::test_ci_fixtures_normalise[fixture-era1-2017-03.csv]             PASSED
tests/test_pipeline.py::test_ci_fixtures_normalise[fixture-era2-2018-12.csv]             PASSED
tests/test_pipeline.py::test_ci_fixtures_normalise[fixture-era3-2026-01.csv]             PASSED
tests/test_pipeline.py::test_ci_fixtures_normalise[fixture-era3-2026-02.csv]             PASSED
tests/test_pipeline.py::test_ci_fixtures_normalise[fixture-era3-2026-03-anomalies.csv]   PASSED
tests/test_pipeline.py::test_loader_is_idempotent                                        PASSED
tests/test_pipeline.py::test_failed_load_rolls_back_so_file_is_retried                   PASSED
tests/test_pipeline.py::test_main_exits_nonzero_on_schema_drift                          PASSED
tests/test_pipeline.py::test_main_exits_zero_on_clean_run                                PASSED
tests/test_pipeline.py::test_run_metadata_is_recorded                                    PASSED
tests/test_pipeline.py::test_crashed_run_is_recorded_as_failed                           PASSED
tests/test_pipeline.py::test_download_failures_are_recorded                              PASSED
tests/test_schema_evolution.py::test_no_header_is_claimed_by_two_eras                    PASSED
tests/test_schema_evolution.py::test_alias_keys_are_normalised                           PASSED
tests/test_schema_evolution.py::test_each_era_covers_all_measures[era1-expected0]        PASSED
tests/test_schema_evolution.py::test_each_era_covers_all_measures[era2-expected1]        PASSED
tests/test_schema_evolution.py::test_each_era_covers_all_measures[era3-expected2]        PASSED
tests/test_schema_evolution.py::test_same_numbers_normalise_identically_in_every_era     PASSED
tests/test_schema_evolution.py::test_era_is_detected_for_each_format                     PASSED
tests/test_schema_evolution.py::test_detect_era_unknown_when_nothing_matches             PASSED
tests/test_schema_evolution.py::test_fingerprint_ignores_case_and_padding_but_not_layout PASSED
tests/test_schema_evolution.py::test_ignored_headers_are_reported_as_unmapped            PASSED
tests/test_schema_evolution.py::test_renamed_measure_column_raises_schema_drift          PASSED

36 passed
```

Tests are self-contained, with no database or network connection required.
Normalisation tests write temporary CSVs and assert on `normalise_csv()` output.
Scraper tests fake HTTP. Loader tests run `load_raw` against SQLite with
attached `raw` and `ops` schemas. Schema-evolution tests check the era alias map
and that the same numbers in all three formats normalise identically. The PostgreSQL path is covered by the CI `dbt-build` job.

---

## Quickstart

### Prerequisites

- Docker Desktop
- Python 3.12 (via `uv` recommended: `uv venv .venv --python 3.12`)
- Node.js 18+

### 1. Start the database

```bash
cd pulseboard
docker compose up -d
```

### 2. Run the ingestion pipeline

```bash
cp .env.example .env          # defaults work with docker-compose as-is
pip install -r requirements.txt
python ingestion/load_raw.py  # fetch → normalise → load (idempotent)
```

Expect ~97 CSV files downloaded and ~20,590 rows loaded across 281 trusts.
Re-running skips files already present. To load CSVs you already have instead
of crawling, use `python ingestion/load_raw.py --source-dir path/to/csvs`.
The script exits non-zero if any file fails.

### 3. Run dbt transformations

```bash
cd dbt_project
dbt deps                      # install dbt-utils
dbt run                       # build staging + marts models
dbt test                      # run 4 data quality tests
```

### 4. Start the dashboard

```bash
cd ../frontend
cp .env.example .env.local
# Edit .env.local:
# POSTGRES_URL=postgresql://pulse:pulse@localhost:5432/pulseboard

npm install
npm run dev
```

Open `http://localhost:3000`.

Steps 2–3 together are `make pipeline` (the same steps the scheduled workflow
runs); `make test` runs the unit tests.

---

## Design decisions

**No ORM in the frontend.** The `postgres` npm package uses tagged template
literals that auto-parameterise every interpolated value. This gives full SQL
expressiveness — window functions, CTEs, `FILTER` aggregates — without an ORM
abstraction layer, and prevents SQL injection by construction.

**Server components query the database directly.** Next.js 14 app-router server
components run on the server per request. There is no separate API route. The
month filter pushes a URL search parameter, triggering a server re-fetch. Band
filtering is client-side since the full month's trust data is already in the
browser.

**Raw layer stores TEXT.** `raw.ae_attendances` holds every ingested value as
TEXT with no type casting. This makes the raw layer append-only and
schema-tolerant — a new column header variant in a future NHS file cannot break
ingestion. All type coercion happens in the dbt staging model where failures
surface as test results rather than pipeline crashes.

**Idempotent ingestion.** `load_raw.py` reads the set of already-loaded
`_source_file`s and passes it to `fetch_nhs.py`, which skips those files as well
as any already on disk. Each file is inserted in one transaction, and downloads
are written to a `.part` file and renamed when complete. A crash therefore never
leaves a half-loaded file or a truncated CSV that a later run would treat as
done. Re-running after a partial failure or a new monthly release is always safe,
and CI checks this by loading the fixtures twice.

**GitHub Actions over Dagster/Prefect.** The pipeline is one linear chain that
runs once a day over ~20k rows. A cron workflow needs no scheduler to host,
keeps run history and logs next to the code, and shares its setup steps with CI.
If the DAG grows (more sources, sensors on NHS publication, backfills by
partition), the same entry points can move into Dagster assets unchanged.

**Dashboard is always rendered per request.** `app/page.tsx` sets
`dynamic = "force-dynamic"`, so `next build` never prerenders a snapshot. What
the dashboard shows is whatever the scheduled pipeline loaded last.

**`generate_schema_name` macro.** Without this dbt override, schemas are prefixed
with the target name: `dev_staging`, `dev_marts`. The macro uses the custom schema
name directly when one is set, producing `staging` and `marts` as intended.
