# PulseBoard

[![CI](https://github.com/h23o/pulseboard/actions/workflows/ci.yml/badge.svg)](https://github.com/h23o/pulseboard/actions/workflows/ci.yml)

An end-to-end data pipeline and dashboard for NHS England's A&E 4-hour
performance statistics. It crawls every monthly CSV NHS England publishes
(April 2018 to date), unifies files whose headers and meaning changed over time,
models them with dbt in PostgreSQL, and serves a Next.js dashboard that queries
the database directly. Every run leaves an audit trail of what loaded, which
header layout each file used, and how every data test did.

The project runs locally: Docker for PostgreSQL, one `make pipeline` to fetch
new NHS releases, and the dashboard on `localhost`. A scheduled GitHub Actions
workflow for running it unattended against a hosted database is included but
switched off (see [below](#scheduled-refresh-pipelineyml)).

**Highlights**

- **Schema evolution handled explicitly.** NHS England changed its CSV headers,
  and reversed the meaning of the 4-hour measure, without versioning the files.
  Every layout maps to one canonical schema, a test proves that the same numbers
  in each format produce identical rows, and an unrecognised layout fails loudly
  instead of loading NULLs. See [docs/schema-evolution.md](docs/schema-evolution.md).
- **Idempotent and ready to schedule.** Each run downloads only new files, loads
  each one in a single transaction, and is safe to re-run after any failure. The
  same steps run locally with `make pipeline`, or daily in GitHub Actions.
- **Observable over time.** Run metadata, per-file header fingerprints and every
  dbt test result are stored. dbt models track drift: missing trusts, sudden drops
  in attendances, outlier months. See [docs/data-quality.md](docs/data-quality.md).
- **Tested against a real database.** CI loads synthetic files from every era into
  PostgreSQL, checks the loader is idempotent, runs `dbt build`, and asserts that
  planted anomalies are detected.

---

## Screenshots

<img width="1857" height="919" alt="image" src="https://github.com/user-attachments/assets/61e75fd0-39e1-4b85-9d24-149b7cbc547f" />
<img width="1343" height="794" alt="image" src="https://github.com/user-attachments/assets/185fe04a-e8b2-4281-a168-b7a32ac5ec2d" />
<img width="1291" height="659" alt="image" src="https://github.com/user-attachments/assets/a827a4d0-38ee-442d-861a-733a73adb3e4" />
<img width="1342" height="796" alt="image" src="https://github.com/user-attachments/assets/5e46d89c-5edf-4b22-bed2-e59f476a281d" />

---

## Architecture

```
┌──────────────────────────────────────────────────────────────────────────┐
│ NHS England: A&E Attendances and Emergency Admissions                    │
│ landing page → one sub-page per financial year → monthly CSVs            │
│ (103 files, April 2018 – October 2026 release)                           │
└──────────────────────────────────────────────────────────────────────────┘
                                     │  HTTP, 300 ms polite delay, only files not yet loaded
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ Python ingestion  (ingestion/)                                           │
│                                                                          │
│ fetch_nhs.py   two-level crawl, atomic downloads                         │
│ normalise.py   era detection, header aliases, over→within, drift guard   │
│ load_raw.py    idempotent, one transaction per file, exits 1 on failure  │
│ run_log.py     records every run and file in ops.*                       │
└──────────────────────────────────────────────────────────────────────────┘
                                     │  SQLAlchemy / psycopg2
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ PostgreSQL 15                                                            │
│                                                                          │
│ raw.ae_attendances           append-only landing table, all TEXT         │
│ staging.stg_ae_attendances   dbt view: period → date, casts, filters     │
│ marts.fct_ae_performance     dbt table: KPIs, bands, ranks, nat. avg     │
│ marts.dim_trusts / dim_dates dbt tables                                  │
│ ops.*                        append-only run, file and dbt-test history  │
│ monitoring.*                 dbt: drift metrics, anomalies, run health   │
└──────────────────────────────────────────────────────────────────────────┘
                                     │  postgres npm package (tagged-template SQL)
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ Next.js 14 dashboard  (frontend/)                                        │
│                                                                          │
│ /               national KPIs, 36-month trend, trust table               │
│ /trust/[code]   one trust's trend vs the national average                │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## How a run works

```
load_raw.py
  ├─ apply docker/init.sql            idempotent: creates raw + ops tables if missing
  ├─ open a run in ops.pipeline_runs
  ├─ fetch_nhs.py
  │    ├─ GET landing page → year sub-pages (regex) → .csv links
  │    ├─ skip files already in raw.ae_attendances
  │    └─ download the rest to data/raw/ (write .part, rename when complete)
  ├─ per file: normalise.py
  │    ├─ decode: utf-8 → utf-8-sig → latin-1 → cp1252
  │    ├─ lower-case + strip headers, map via SHARED_ALIASES + ERA_ALIASES
  │    ├─ era 2/3: within_4hr = attendances − over_4hr
  │    ├─ required columns missing? → SchemaDriftError (file not loaded)
  │    └─ drop total / blank rows → 9 canonical TEXT columns
  ├─ per file: insert into raw.ae_attendances in one transaction
  ├─ per file: record era, fingerprint, counts, errors in ops.file_loads
  └─ close the run; exit 1 if any file failed

dbt build
  ├─ staging.stg_ae_attendances       MSitAE-MARCH-2026 → 2026-03-01, '-' → NULL, ::integer
  ├─ marts.fct_ae_performance         totals, % within 4 h, band, national avg, rank
  ├─ marts.dim_trusts, dim_dates
  ├─ monitoring.*                     drift metrics, anomalies, pipeline health
  ├─ data tests                       errors fail the build; drift checks warn
  └─ on-run-end hook                  every model/test result → ops.dbt_results

dbt source freshness                  raw: warn 35 d / error 90 d; ops runs: warn 2 d / error 7 d
```

---

## Data quality problems solved

Figures below are from a full load of the October 2026 release (103 files).

### 1. Three header eras, and a reversed measure

| Era | Months in current archive | 4-hour column counts |
|---|---|---|
| 1 | Pre-2018 extracts, not linked from the current NHS pages | attendances **within** 4 h (successes) |
| 2 | Apr 2018 – Mar 2020 (24 files) | attendances **over** 4 h (breaches) |
| 3 | Apr 2020 – present (79 files, 3 header layouts) | attendances **over** 4 h, different wording |

57 header aliases in [`config.py`](ingestion/config.py), grouped by era, map
every variant onto nine canonical columns. Eras 2 and 3 are converted on the way
in (`within = attendances − over`), so the raw table has one meaning for every
row. A file whose headers no longer provide the required columns raises
`SchemaDriftError` rather than loading NULLs that look like zero attendances.
Era 1 has no files in the current crawl, but it remains supported and covered by
a fixture, for older extracts loaded with `--source-dir`.

The full mapping, where each concern is handled, the test layers and a runbook
for the next format change are in
**[docs/schema-evolution.md](docs/schema-evolution.md)**.

### 2. Summary rows mixed into the data

Every file contains a national total row, written as `TOTAL` (75 files),
`Total` (15) or even `TOTAl` (1), or a row with a blank org code (12). Loaded
as-is, it would be counted as a trust and double national totals.
`normalise.py` drops these case-insensitively, along with repeated header rows,
and records how many rows each file lost in `ops.file_loads.rows_dropped`. The
dbt staging model applies the same filter as a second safety net.

### 3. Malformed and extended exports

Within Era 3 there are four physical header layouts. One added booked-appointment
columns in August 2020, and the September 2024 file has stray `unnamed: 22…26`
and `a` columns. Unknown extra columns are ignored but recorded per file, and
each layout gets a fingerprint in `monitoring.schema_versions`. That is how the
September 2024 file was spotted. It loaded correctly because its required
columns were intact.

### 4. Period strings and encodings

All current files use `MSitAE-MONTH-YYYY` periods. The staging model also parses
the older `Month YYYY` form, and any unparseable value becomes a NULL
`month_date`, which fails a `not_null` test. All current files are UTF-8, five
with a byte-order mark; the decoder falls back through `utf-8-sig`, `latin-1` and
`cp1252` for older extracts. Values stay TEXT until staging, so a malformed
number shows up as a test failure instead of a crashed load.

### 5. CSV links hidden behind year sub-pages

The landing page links to one sub-page per financial year, not to the CSVs, so a
single-level crawl finds nothing. `fetch_nhs.py` crawls landing page → year pages
→ CSV links. If the crawl finds no links at all (the page layout changed), it
raises `NoCsvLinksFound` and the run fails.

---

## Orchestration & CI/CD

Both workflows call the same entry points you run locally, and `make pipeline`
reproduces the scheduled run. CI runs on every push; the scheduled refresh is
currently **disabled**, because the project runs locally.

### Scheduled refresh: [`pipeline.yml`](.github/workflows/pipeline.yml)

*Currently disabled. To turn it on, see
[Running unattended against a hosted database](#running-unattended-against-a-hosted-database).*

When enabled, it runs daily at 10:17 UTC, or manually via "Run workflow"
(optionally with `--full-refresh`). NHS England publishes on the second Thursday
of each month at 09:30 UK time, so a release is picked up the same day. On other
days a run costs about ten page requests, because only files not yet loaded are
downloaded.

Steps: check secrets → `load_raw.py --init-db` → `load_raw.py` → `dbt build` →
`dbt source freshness` → upload dbt artifacts. A shared `PIPELINE_RUN_ID` links
the loader's records to dbt's.

How each failure surfaces:

| Situation | Result |
|---|---|
| A file fails to download, normalise or load | Loader exits 1 and the job goes red; other files still load and `dbt build` still runs |
| The NHS page layout changes (no CSV links found) | `NoCsvLinksFound`; job goes red |
| NHS changes the CSV header layout | `SchemaDriftError`; file not loaded, job goes red, new layout visible in `schema_versions` |
| Crash midway through a file | That file's transaction rolls back, so the next run retries it |
| A trust disappears, or national volume is an outlier | Warn-level test; build passes, warning kept in `ops.dbt_results` |
| A data test fails (duplicate trust-month, % outside 0–100) | `dbt build` goes red |
| Nothing new loaded for 35 / 90 days | Source freshness warns / fails |
| The schedule itself stops running | `ops.pipeline_runs` freshness warns after 2 days, fails after 7 |
| Two runs overlap | Concurrency group queues the second; neither is cancelled mid-load |

### Continuous integration: [`ci.yml`](.github/workflows/ci.yml)

On every push to `main` and every pull request:

| Job | What it checks |
|---|---|
| Python unit tests | `pytest` (36 tests, no database or network needed) |
| Load fixtures + dbt build | PostgreSQL 15 service container. Loads [synthetic fixtures](tests/fixtures/nhs_csv/) from all three eras with the real loader, re-runs it and **asserts zero new rows**, runs `dbt build` and source freshness. Asserts mart row counts, the eras recorded in `ops.file_loads`, that the planted anomalies (a missing trust, a ~65 % drop) are detected, and that the resulting warning is recorded in `ops.dbt_results` |
| Frontend | `npm ci`, `tsc --noEmit`, `next build` |

---

## Data quality & pipeline health over time

Every run leaves a record, so pipeline health and data drift can be inspected
historically rather than only in one run's logs.

| Table | Written by | One row per | Answers |
|---|---|---|---|
| `ops.pipeline_runs` | loader | run | When it ran, what loaded, why it failed |
| `ops.file_loads` | loader | file per run | Era, header fingerprint, ignored headers, rows dropped, trusts, attendances |
| `ops.dbt_results` | dbt hook | model/test per invocation | Every test outcome over time, including warnings |
| `monitoring.dq_monthly_metrics` | dbt | data month | Trusts missing / new, skipped months, MoM change, z-score vs trailing 12 months |
| `monitoring.dq_trust_anomalies` | dbt | trust-month anomaly | Attendance drops and spikes, 4-hour swings, trusts missing from a month |
| `monitoring.pipeline_health` | dbt view | pipeline run | Loader + dbt outcome, overall status success / warn / failed |
| `monitoring.schema_versions` | dbt view | header layout | Every layout ever seen, its era, and whether it loaded |

**What it found on the real archive:** March and April 2020 are national
outliers (z = −8.8 and −6.3), and 189 trusts dropped together in April 2020: the
COVID-19 lockdown. Many trusts moving at once points to a national cause rather
than a data fault. There were no coverage drops or skipped months. Details,
thresholds and example queries are in
[docs/data-quality.md](docs/data-quality.md). `make health` prints recent runs
and the latest month's metrics.

---

## Testing

| Suite | Tests | Covers |
|---|---|---|
| [`tests/test_ingestion.py`](tests/test_ingestion.py) | 6 | Null markers, header/total rows, Era 2 and 3 aliasing, latin-1, output columns |
| [`tests/test_pipeline.py`](tests/test_pipeline.py) | 19 | Link discovery, skipping loaded files, atomic downloads, idempotency, rollback, exit codes, run metadata, crash and download-failure records |
| [`tests/test_schema_evolution.py`](tests/test_schema_evolution.py) | 11 | Alias map is unambiguous, each era covers all measures, **same numbers in all three formats normalise identically**, era detection, fingerprints, drift guard |
| dbt data tests | 22 | Not-null / unique trust-month, 4-hour % in 0–100, `ops` table integrity, monitoring model keys, unknown layout in latest run (error); latest-month coverage, volume and gap checks (warn) |

`pytest` runs without a database or network: HTTP is faked and the loader runs
against SQLite with attached `raw` and `ops` schemas. The PostgreSQL path is
covered by the CI `dbt-build` job. On the full archive, `dbt build` finishes
with `PASS=32 WARN=0 ERROR=0` (8 models, 22 tests, 2 hooks).

---

## Quickstart

**Prerequisites:** Docker, Python 3.12+, Node.js 18+ (CI uses Python 3.12 and
Node 20). On Linux, your user must be in the `docker` group
(`sudo usermod -aG docker $USER`, then log out and back in).

```bash
git clone https://github.com/h23o/pulseboard.git
cd pulseboard

make venv                      # create .venv and install Python dependencies
docker compose up -d --wait    # start PostgreSQL and wait until it's healthy
make pipeline                  # crawl → load → dbt build → freshness
make health                    # recent runs + latest month's drift metrics
```

The first run downloads the full archive (~100 files) and loads ~21,700
trust-months across 283 trusts, which takes a few minutes. Later runs only
fetch new files. Connection settings default to the Docker container; copy
`.env.example` to `.env` to override them.

Then start the dashboard:

```bash
cd frontend
echo "POSTGRES_URL=postgresql://pulse:pulse@localhost:5432/pulseboard" > .env.local
npm install
npm run dev                    # http://localhost:3000
```

### Make targets

| Target | Does |
|---|---|
| `make venv` | Create `.venv` and install dependencies (other targets use it automatically) |
| `make test` | Unit tests |
| `make db-init` | Create or upgrade the `raw` and `ops` schemas in an existing database |
| `make ingest` | Crawl NHS England and load new files |
| `make transform` | `dbt deps` + `dbt build` |
| `make freshness` | `dbt source freshness` |
| `make pipeline` | `ingest` → `transform` → `freshness`, with one shared run id |
| `make health` | Recent pipeline runs and the latest month's drift metrics |
| `make frontend-check` | Type-check and build the dashboard as CI does |

To load CSVs you already have instead of crawling:
`.venv/bin/python ingestion/load_raw.py --source-dir path/to/csvs`.

### Keeping it up to date

NHS England publishes a new month on the second Thursday of each month. Start the
database and run `make pipeline` afterwards; it fetches only the new files and
rebuilds the models. The dashboard reads the database on every request, so a
refresh shows the new month.

### Running unattended against a hosted database

Not set up at the moment. To run the daily refresh in GitHub Actions instead of
locally:

1. Create a hosted PostgreSQL (e.g. Neon, Supabase or RDS).
2. Add repository secrets `DB_HOST`, `DB_NAME`, `DB_USER` and `DB_PASSWORD`
   (optionally `DB_PORT`). TLS defaults to `PGSSLMODE=require`; set a repository
   *variable* `PGSSLMODE` to change it.
3. Re-enable the workflow and run it once: `gh workflow enable pipeline.yml`,
   then `gh workflow run pipeline.yml`. The first run creates the schemas and
   backfills the archive.
4. Deploy the dashboard with `POSTGRES_URL` pointing at the same database.

---

## Project structure

```
pulseboard/
├── .github/workflows/
│   ├── ci.yml                    Unit tests, fixture load + dbt build, frontend build
│   └── pipeline.yml              Daily ingest → dbt build → freshness (disabled)
├── Makefile                      venv / test / pipeline / health …
├── docker-compose.yml            PostgreSQL 15
├── docker/init.sql               raw + ops schemas and tables (single source of DDL)
├── docs/
│   ├── schema-evolution.md       How the NHS header eras are unified and tested
│   └── data-quality.md           Run history, drift metrics, anomaly detection
├── ingestion/
│   ├── config.py                 Settings, DB URL, header aliases by era
│   ├── fetch_nhs.py              Two-level crawler
│   ├── normalise.py              Era detection, normalisation, drift guard
│   ├── load_raw.py               Idempotent loader and CLI
│   └── run_log.py                Run / file metadata → ops schema
├── dbt_project/
│   ├── macros/                   safe_divide, generate_schema_name, log_dbt_results
│   ├── models/staging/           stg_ae_attendances
│   ├── models/marts/             fct_ae_performance, dim_trusts, dim_dates
│   ├── models/monitoring/        dq_monthly_metrics, dq_trust_anomalies,
│   │                             pipeline_health, schema_versions
│   └── tests/                    4-hour range check, latest-month drift checks
├── tests/
│   ├── test_ingestion.py
│   ├── test_pipeline.py
│   ├── test_schema_evolution.py
│   └── fixtures/nhs_csv/         Synthetic CSVs: every era + an anomaly month
└── frontend/
    ├── lib/db.ts                 Typed query functions
    ├── components/               KPICard, TrendChart, TrustTable, FilterPanel
    └── app/                      / (national) and /trust/[code] server components
```

---

## Tech stack

| Layer | Technology |
|---|---|
| Ingestion | Python 3.12+, requests, BeautifulSoup, pandas, SQLAlchemy |
| Database | PostgreSQL 15 (Docker locally; any hosted Postgres if deployed) |
| Transformation | dbt-core (tested on 1.12), dbt-postgres, dbt-utils |
| Orchestration / CI | GitHub Actions: push/PR checks with a Postgres service container; daily cron workflow (disabled) |
| Frontend | Next.js 14 (App Router, server components), TypeScript, Tailwind CSS, Recharts |
| DB client | `postgres` npm package (tagged-template auto-parameterisation) |
| Testing | pytest, pytest-mock, dbt data tests |

---

## Design decisions

**Map early, type late.** Structural differences between eras (which column is
which, what the 4-hour measure means) are resolved in Python before loading,
because the raw table has fixed columns. Everything else stays TEXT until the
dbt staging model, so a malformed value shows up as a failed test, not a failed
load.

**Idempotent, transactional loads.** The loader asks the database which files
are already loaded and skips them, so an ephemeral CI runner downloads only new
files. Each file is inserted in one transaction, and downloads are written to a
`.part` file and renamed when complete. A crash never leaves a half-loaded file
or a truncated CSV that a later run would treat as done. CI checks this by
loading the fixtures twice.

**Fail loudly, warn on drift.** Anything that means the data is wrong (a failed
file, an unknown layout, a duplicate, an impossible percentage) fails the run.
Anything that might be a real-world change (a trust disappearing, an outlier
month) warns, so the dashboard still refreshes and the warning is kept in
`ops.dbt_results`.

**History is append-only.** `ops` tables are written by the pipeline and never
rebuilt; `monitoring` models are rebuilt from them on every run. The audit trail
survives `--full-refresh` and model changes.

**GitHub Actions over Dagster or Prefect.** The pipeline is one linear chain run
once a day over ~22k rows. A cron workflow needs no scheduler to host, keeps run
logs next to the code, and shares its setup with CI. If the DAG grows (more
sources, publication sensors, partitioned backfills), the same entry points can
become Dagster assets.

**No ORM, no API layer.** Next.js server components query PostgreSQL directly
with the `postgres` package, whose tagged templates parameterise every value.
That keeps full SQL (window functions, CTEs, `FILTER`) and prevents injection by
construction. The month filter is a URL parameter that triggers a server
re-render. Band filtering happens client-side, since the month's trust data is
already in the browser.

**Always rendered per request.** `app/page.tsx` sets `dynamic = "force-dynamic"`,
so `next build` never bakes in a snapshot. The dashboard always shows what the
pipeline loaded last.

**`generate_schema_name` override.** Models land in `staging`, `marts` and
`monitoring` rather than dbt's default `dev_staging` style names.

---

## Known limitations

- **Revised NHS files.** NHS England republishes revised months under new file
  names (e.g. `April-2026-Revised-12.11.26-…csv`). The loader keys on filename, so
  a revision of a month already loaded would add a second copy. The
  `unique(month_date, org_code)` test would then fail the build. That is loud,
  but it needs a fix (keep the latest file per month in staging, or replace that
  month's rows on load) before the next revision of an already-loaded month is
  published.
- **Same headers, reversed meaning.** A format change that keeps the column names
  but flips their meaning can't be caught structurally. It would show up as
  4-hour swings across most trusts in `dq_trust_anomalies`.
- **Per-file history starts at first load.** `ops.file_loads` covers files
  processed since run metadata was added. A fresh database has the full history.
- **Unpinned dependencies.** `requirements.txt` sets minimum versions only, so a
  fresh `make venv` or CI run can pick up a new dbt release.
- **Pipeline health isn't on the dashboard yet.** It's available through SQL and
  `make health`.
