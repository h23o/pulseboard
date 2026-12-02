# Local equivalents of the CI and scheduled-pipeline steps.
# Requires the venv to be active (or PY=.venv/bin/python) and, for anything
# touching the database, `docker compose up -d`.

PY         ?= python
DBT_TARGET ?= dev
DBT        := cd dbt_project && dbt

# Steps depend on each other (ingest → transform → freshness): never run them
# concurrently, even if the environment sets -j.
.NOTPARALLEL:

.PHONY: help test db-init ingest transform freshness pipeline health frontend-check

help:  ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

test:  ## Unit tests (no database or network needed)
	$(PY) -m pytest tests/ -v

db-init:  ## Create/upgrade raw + ops schemas (docker/init.sql) in an existing DB
	$(PY) ingestion/load_raw.py --init-db

ingest:  ## Crawl NHS England and load any new CSVs into raw
	$(PY) ingestion/load_raw.py

transform:  ## dbt deps + build (models and tests)
	$(DBT) deps --profiles-dir .
	$(DBT) build --profiles-dir . --target $(DBT_TARGET)

freshness:  ## dbt source freshness on raw.ae_attendances
	$(DBT) source freshness --profiles-dir . --target $(DBT_TARGET)

# One id shared by the loader and dbt so monitoring.pipeline_health links them.
pipeline: export PIPELINE_RUN_ID := local-$(shell date -u +%Y%m%dT%H%M%SZ)
pipeline: ingest transform freshness  ## Same steps as .github/workflows/pipeline.yml

health:  ## Show recent pipeline runs and the latest month's drift metrics
	@cd dbt_project && dbt show --profiles-dir . --target $(DBT_TARGET) --limit 10 \
		--inline "select pipeline_run_id, started_at, overall_status, rows_inserted, tests_warned, tests_failed, tests_not_passing from {{ ref('pipeline_health') }} order by started_at desc"
	@cd dbt_project && dbt show --profiles-dir . --target $(DBT_TARGET) --limit 3 \
		--inline "select month_date, trusts_reporting, trusts_missing, trusts_new, attendances_mom_pct, attendances_zscore, is_trust_coverage_drop, is_attendance_anomaly from {{ ref('dq_monthly_metrics') }} order by month_date desc"

frontend-check:  ## Type-check and build the dashboard (as CI does)
	cd frontend && npm ci && npx tsc --noEmit && npm run build
