# Data quality & pipeline health over time

A failed test in one run's console output is gone once the logs expire.
PulseBoard keeps an append-only history of every run, plus dbt models that
compare each data month with the months before it. This answers questions
like "when did trust coverage last drop?", "which tests have been warning
this quarter?" and "did last night's run load anything?".

```
 ingestion/load_raw.py ──► ops.pipeline_runs   one row per loader run
                       └─► ops.file_loads      one row per file per run
 dbt on-run-end hook   ──► ops.dbt_results     one row per model/test per invocation
                                │
       marts.fct_ae_performance │
                 │              ▼
                 ▼        monitoring.pipeline_health   (view)
 monitoring.dq_monthly_metrics   monitoring.schema_versions (view)
 monitoring.dq_trust_anomalies
                 │
                 ▼
 warn-level tests on the latest month ──► recorded in ops.dbt_results
```

`ops` is written by the pipeline and never rebuilt, so it is the history.
`monitoring` is rebuilt by dbt on every run from `ops` and the marts.
All `ops` tables are defined in [`docker/init.sql`](../docker/init.sql). The
loader applies that file on every run, so existing databases pick up new
tables automatically. To apply it by hand, run `make db-init`.

A single `PIPELINE_RUN_ID` (`gh-<run id>-<attempt>` in Actions,
`local-<timestamp>` under `make pipeline`) tags both the loader rows and the
dbt rows, so one run can be traced from download to the last test.

---

## Tables

### `ops.pipeline_runs`: did each run work?

`status` (`running` / `success` / `failed`), `mode` (`crawl` / `local`),
`trigger` (`schedule`, `push`, `workflow_dispatch`, `local`), `git_sha`,
files seen / loaded / skipped, `rows_inserted`, `failures` (JSON list), and
`error`, which is set if the run crashed (e.g. the crawl found no CSV links).
A row left in `running` means the job was killed mid-run.

### `ops.file_loads`: what did each file look like?

Per file: `status` (`loaded`, `already_loaded`, `empty`, `failed`,
`download_failed`), the detected **`era`**, a **`header_fingerprint`**, the
**`unmapped_columns`** that were ignored, `rows_read`, `rows_dropped`
(header, total and blank rows), `rows_loaded`, `trusts`, `total_attendances`,
`periods` and `error`. Era and fingerprint tie into
[schema-evolution.md](schema-evolution.md).

### `ops.dbt_results`: how did every model and test do?

`status` (`success` / `pass` / `warn` / `fail` / `error` / `skipped`),
`failures` (the count of failing rows), execution time and message, for each
`dbt build` / `run` / `test`. Warn-level tests are recorded too, so drift is
kept even though it does not fail the build.

### `monitoring.dq_monthly_metrics`: is this month like the previous ones?

One row per data month:

| Column(s) | Meaning |
|---|---|
| `trusts_reporting`, `trusts_missing`, `trusts_new`, `trust_coverage_ratio` | Trusts that vanished or appeared vs the previous reported month |
| `months_since_prev`, `is_month_gap` | A skipped NHS release |
| `total_attendances`, `attendances_mom_pct` | National volume and month-on-month change |
| `attendances_zscore`, `trailing_months` | Volume vs the trailing 12 reported months |
| `trusts_without_4hr_pct` | Trust rows with no computable 4-hour % (zero attendances) |
| `national_4hr_pct_weighted` | Attendance-weighted national 4-hour %; a sudden jump can mean a reversed measure |
| `is_trust_coverage_drop`, `is_attendance_anomaly`, `is_latest_month` | Flags, thresholded by vars (below) |

### `monitoring.dq_trust_anomalies`: which trusts broke from their own history?

One row per (month, trust, `anomaly_type`). Each trust is compared with the
mean of its previous `dq_baseline_months` reported months:

| `anomaly_type` | Rule | Typical cause |
|---|---|---|
| `attendance_drop` | ≥ 40 % below baseline | Partial submission, site closure, dropped rows |
| `attendance_spike` | ≥ 100 % above baseline | Merger, double-counted file |
| `performance_swing` | 4-hour % moves ≥ 20 points | Over/within mix-up in a new layout |
| `missing_from_month` | Reported last month, absent this month | Merger, closure, rows lost in normalisation |

This table holds the full history, so real events (e.g. the spring 2020 COVID
drop) appear next to data problems. Filter by month and look for patterns.
Many trusts flagged in the same month usually means a real-world event or a
format change, not individual trust problems.

### `monitoring.pipeline_health`: one line per run

Joins the three `ops` tables per `PIPELINE_RUN_ID`: rows loaded, eras seen,
files with unknown layouts, models built or errored, tests passed / warned /
failed, the names of tests that didn't pass, and an `overall_status`
(`success` / `warn` / `failed` / `running`). It is a view, so it includes the
dbt results of the run that built it.

### `monitoring.schema_versions`: every header layout seen

One row per `header_fingerprint`, with its era, first file, file count,
failed loads and unmapped headers. A new row means NHS changed its layout.

---

## Tests that turn metrics into signals

| Test | Severity | Fires when |
|---|---|---|
| `dq_latest_month_trust_coverage` | warn | Latest month has < 90 % of the previous month's trusts |
| `dq_latest_month_attendance_volume` | warn | Latest month's national attendances have \|z\| > 3 (with ≥ 6 months of history) |
| `dq_latest_month_no_gap` | warn | A calendar month is missing before the latest month |
| `ops_no_unknown_schema_in_latest_run` | **error** | The last loader run met a header layout matching no known era |
| source freshness `ops.pipeline_runs` | warn 2 d / error 7 d | The daily schedule itself has stopped running |
| source freshness `raw.ae_attendances` | warn 35 d / error 90 d | Nothing new loaded (scraper finds nothing, or NHS stopped publishing) |

Only the latest month is tested, so historical events such as COVID don't
warn forever. Every outcome lands in `ops.dbt_results`.

**Thresholds** are dbt vars in
[`dbt_project.yml`](../dbt_project/dbt_project.yml) (`dq_trust_drop_ratio`,
`dq_pct_swing_points`, `dq_trust_coverage_min_ratio`, …). Override them for a
single run with `--vars '{dq_trust_drop_ratio: 0.5}'`.

---

## Useful queries

`make health` prints recent runs and the latest drift metrics. For more:

```sql
-- Last two weeks of runs
select pipeline_run_id, started_at, overall_status, rows_inserted,
       tests_warned, tests_failed, tests_not_passing
from monitoring.pipeline_health
order by started_at desc
limit 14;

-- Which tests have warned or failed in the last 90 days, and how often
select name, status, count(*) as runs, max(run_started_at) as last_seen
from ops.dbt_results
where resource_type = 'test'
  and status in ('warn', 'fail', 'error')
  and run_started_at > now() - interval '90 days'
group by name, status
order by runs desc;

-- Months where coverage dropped or volume was anomalous
select month_date, trusts_reporting, trusts_missing, trusts_new,
       attendances_mom_pct, attendances_zscore
from monitoring.dq_monthly_metrics
where is_trust_coverage_drop or is_attendance_anomaly or is_month_gap
order by month_date desc;

-- Trust anomalies in the latest month
select org_code, trust_name, anomaly_type, observed_value, baseline_value, change, change_unit
from monitoring.dq_trust_anomalies
where month_date = (select max(month_date) from monitoring.dq_trust_anomalies)
order by anomaly_type, change;

-- Months where many trusts swung at once (format change or real event?)
select month_date, anomaly_type, count(*) as trusts
from monitoring.dq_trust_anomalies
group by month_date, anomaly_type
having count(*) >= 20
order by month_date desc;

-- Files that failed, and why
select f.processed_at, f.source_file, f.status, f.era, f.error
from ops.file_loads f
where f.status in ('failed', 'download_failed')
order by f.processed_at desc;

-- Rows dropped during normalisation, per file (sudden increases = new junk rows)
select source_file, era, rows_read, rows_dropped, rows_loaded, trusts
from ops.file_loads
where status = 'loaded'
order by processed_at desc;
```

---

## What it found on the real archive

First full load (October 2026 release: 103 files, 21,738 trust-months,
283 trusts, April 2018 – October 2026). All 22 dbt tests passed, with no
warnings, and every file loaded:

| Finding | Where it shows | Interpretation |
|---|---|---|
| March and April 2020 attendances are outliers (z = −8.8 and −6.3; −22 % and −40 % MoM) | `dq_monthly_metrics.is_attendance_anomaly` | The COVID-19 lockdown, a real event |
| 189 trusts with `attendance_drop` in April 2020, 55 in May, 23 in June | `dq_trust_anomalies` (the "many trusts in one month" query) | Same event. Many trusts moving together is the signature of a national cause, not a data fault |
| March and May 2024 just above z = 3 | `dq_monthly_metrics` | Record attendance months; borderline, worth a look but expected |
| Four header layouts, two of them semantic eras | `schema_versions` | See [schema-evolution.md](schema-evolution.md#what-the-current-archive-actually-contains) |
| September 2024 file has stray `unnamed:` columns | `schema_versions.unmapped_columns` | A malformed NHS export; loaded correctly because the required columns were intact |
| No trust-coverage drops or skipped months | `dq_monthly_metrics` | Publication has been complete since April 2018 |

The latest-month tests only judge the newest month, so the 2020 outliers stay
visible in the tables without warning on every run.

---

## Backfilling history

`ops.file_loads` and `schema_versions` cover files processed after this
feature was added. Because already-loaded files are skipped, an existing
database won't have per-file metadata for its back catalogue. To build the
full picture, reload into a fresh database (`docker compose down -v && docker
compose up -d && make pipeline`). `dq_monthly_metrics` and
`dq_trust_anomalies` are computed from the marts, so they cover the whole
archive straight away.
