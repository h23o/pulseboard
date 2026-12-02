# Local equivalents of the CI and scheduled-pipeline steps.
# Requires the venv to be active (or PY=.venv/bin/python) and, for anything
# touching the database, `docker compose up -d`.

PY         ?= python
DBT_TARGET ?= dev
DBT        := cd dbt_project && dbt

.PHONY: help test ingest transform freshness pipeline frontend-check

help:  ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

test:  ## Unit tests (no database or network needed)
	$(PY) -m pytest tests/ -v

ingest:  ## Crawl NHS England and load any new CSVs into raw
	$(PY) ingestion/load_raw.py

transform:  ## dbt deps + build (models and tests)
	$(DBT) deps --profiles-dir .
	$(DBT) build --profiles-dir . --target $(DBT_TARGET)

freshness:  ## dbt source freshness on raw.ae_attendances
	$(DBT) source freshness --profiles-dir . --target $(DBT_TARGET)

pipeline: ingest transform freshness  ## Same steps as .github/workflows/pipeline.yml

frontend-check:  ## Type-check and build the dashboard (as CI does)
	cd frontend && npm ci && npx tsc --noEmit && npm run build
