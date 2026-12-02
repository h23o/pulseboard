"""
load_raw.py – Load normalised DataFrames into raw.ae_attendances.

Design principles
──────────────────
* Append-only: raw.ae_attendances is never truncated or updated.
* Idempotent:  if a source_file has already been loaded, all its rows are
               skipped — re-running the script is safe.
* Atomic:      each file is inserted in a single transaction, so a crash
               mid-load never leaves a half-loaded file that later runs
               would mistake for "already loaded".
* Auditable:   every row carries _ingested_at (timestamp) and _source_file
               so downstream models know the provenance of each record.
* Fail loudly: the process exits non-zero if any file fails to download,
               normalise or load, so schedulers and CI mark the run red.
* Observable:  every run and every file is recorded in ops.pipeline_runs /
               ops.file_loads (see run_log.py), including crashes.

Usage
─────
    python ingestion/load_raw.py                      # crawl NHS site → load
    python ingestion/load_raw.py --source-dir DIR     # load local CSVs only
    python ingestion/load_raw.py --init-db            # create schemas/tables only
"""

import argparse
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from config import DB_URL
from fetch_nhs import fetch_all_csvs
from normalise import SchemaDriftError, normalise_csv_with_report
from run_log import FileLoad, RunLog, ensure_schema

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

RAW_TABLE   = "ae_attendances"
RAW_SCHEMA  = "raw"


def _get_engine() -> Engine:
    """Return a SQLAlchemy engine connected to the PulseBoard database."""
    return create_engine(DB_URL, pool_pre_ping=True)


def _already_loaded(conn, source_file: str) -> bool:
    """
    Return True if *source_file* already has rows in raw.ae_attendances.

    Parameters
    ----------
    conn:        Active SQLAlchemy connection.
    source_file: Basename of the CSV file (used as the idempotency key).
    """
    result = conn.execute(
        text(
            "SELECT 1 FROM raw.ae_attendances "
            "WHERE _source_file = :sf LIMIT 1"
        ),
        {"sf": source_file},
    )
    return result.fetchone() is not None


def loaded_source_files(engine: Engine) -> set[str]:
    """Return every _source_file already present in raw.ae_attendances."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT DISTINCT _source_file FROM raw.ae_attendances")
        )
        return {r[0] for r in rows if r[0] is not None}


def load_to_raw(
    df: pd.DataFrame,
    source_file: str,
    engine: Engine | None = None,
) -> int:
    """
    Insert *df* into raw.ae_attendances, tagging each row with metadata.

    The load is skipped entirely if *source_file* was already loaded on a
    previous run (idempotent behaviour).  The check and the insert run in one
    transaction, so either every row of the file lands or none does.

    Parameters
    ----------
    df:          Clean DataFrame produced by ``normalise_csv``.
    source_file: Logical name of the source file (used as idempotency key
                 and stored in ``_source_file``).  Typically the basename.
    engine:      Optional engine to reuse; one is created if omitted.

    Returns
    -------
    Number of rows actually inserted (0 if the file was already loaded).
    """
    engine = engine or _get_engine()

    load_df = df.copy()
    load_df["_ingested_at"] = datetime.now(tz=timezone.utc).isoformat()
    load_df["_source_file"] = source_file

    # Reorder to match table column order
    cols = [
        "_ingested_at", "_source_file",
        "period", "org_code", "org_name",
        "type1_att", "type1_4hr",
        "type2_att", "type2_4hr",
        "other_att", "other_4hr",
    ]
    # Only include columns that exist in both df and the target column list
    insert_cols = [c for c in cols if c in load_df.columns]
    load_df = load_df[insert_cols]

    with engine.begin() as conn:
        if _already_loaded(conn, source_file):
            log.info("Skipping %s – already in raw table.", source_file)
            return 0

        load_df.to_sql(
            name=RAW_TABLE,
            con=conn,
            schema=RAW_SCHEMA,
            if_exists="append",
            index=False,
            method="multi",
            chunksize=500,
        )

    row_count = len(load_df)
    log.info("Inserted %d rows from %s.", row_count, source_file)
    return row_count


# ── Pipeline entry point ────────────────────────────────────────────────────


@dataclass
class RunSummary:
    """Counts for one pipeline run, used for logs, exit code and CI summary."""

    run_id: str = ""
    files_seen: int = 0
    files_loaded: int = 0
    files_skipped: int = 0
    rows_inserted: int = 0
    failures: list[str] = field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [
            "### Ingestion summary",
            "",
            "| Metric | Value |",
            "|---|---|",
            f"| Run id (ops.pipeline_runs) | `{self.run_id}` |",
            f"| Files to process | {self.files_seen} |",
            f"| Files loaded | {self.files_loaded} |",
            f"| Files skipped (already loaded / empty) | {self.files_skipped} |",
            f"| Rows inserted | {self.rows_inserted} |",
            f"| Failures | {len(self.failures)} |",
        ]
        if self.failures:
            lines += ["", "**Failures**", ""]
            lines += [f"- `{f}`" for f in self.failures]
        return "\n".join(lines) + "\n"


def _write_ci_summary(summary: RunSummary) -> None:
    """Append the run summary to the GitHub Actions job summary, if present."""
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(summary.to_markdown())


def _process_file(filepath: Path, engine, summary: RunSummary) -> FileLoad:
    """Normalise and load one file, returning its ops.file_loads record."""
    rec = FileLoad(source_file=filepath.name)
    try:
        df, report = normalise_csv_with_report(filepath)
        rec.era = report.era
        rec.header_fingerprint = report.header_fingerprint
        rec.unmapped_columns = report.unmapped_columns
        rec.rows_read = report.rows_read
        rec.rows_dropped = report.rows_dropped

        if df.empty:
            log.warning("Empty DataFrame from %s – skipping.", filepath.name)
            rec.status, rec.rows_loaded = "empty", 0
            summary.files_skipped += 1
            return rec

        rec.profile(df)
        inserted = load_to_raw(df, source_file=filepath.name, engine=engine)
    except Exception as exc:
        if isinstance(exc, SchemaDriftError):
            log.error("Schema drift: %s", exc)
            rec.era = exc.report.era
            rec.header_fingerprint = exc.report.header_fingerprint
            rec.unmapped_columns = exc.report.unmapped_columns
            rec.rows_read = exc.report.rows_read
        else:
            log.error("Failed to process %s: %s", filepath.name, exc, exc_info=True)
        rec.status, rec.error = "failed", f"{type(exc).__name__}: {exc}"
        summary.failures.append(f"process: {filepath.name}")
        return rec

    rec.rows_loaded = inserted
    if inserted:
        rec.status = "loaded"
        summary.files_loaded += 1
        summary.rows_inserted += inserted
    else:
        rec.status = "already_loaded"
        summary.files_skipped += 1
    return rec


def run(source_dir: Path | None = None) -> RunSummary:
    """
    End-to-end pipeline: fetch CSVs → normalise → load to raw.

    1. Without *source_dir*: crawls NHS England via ``fetch_all_csvs``,
       skipping files that are already in raw.ae_attendances so that a fresh
       CI runner only downloads newly published files.
       With *source_dir*: loads every ``*.csv`` in that directory instead
       (used by CI with test fixtures, and for manual backfills).
    2. For each file, calls ``normalise_csv_with_report`` to clean it.
    3. Calls ``load_to_raw`` to insert into raw.ae_attendances.

    The run and each file are recorded in the ops schema.  If the run
    crashes (e.g. the crawl finds no CSV links) the run row is still closed
    with status 'failed' and the error, then the exception is re-raised.
    """
    engine = _get_engine()
    ensure_schema(engine)
    run_log = RunLog(engine, mode="local" if source_dir is not None else "crawl")
    run_log.start()
    summary = RunSummary(run_id=run_log.run_id)

    try:
        if source_dir is not None:
            local_files = sorted(source_dir.glob("*.csv"))
            log.info("Loading %d local CSV file(s) from %s", len(local_files), source_dir)
        else:
            fetched = fetch_all_csvs(skip_filenames=loaded_source_files(engine))
            local_files = fetched.paths
            for url in fetched.failed_urls:
                summary.failures.append(f"download: {url}")
                run_log.record_file(FileLoad(
                    source_file=Path(urlparse(url).path).name,
                    status="download_failed",
                    error=url,
                ))

        summary.files_seen = len(local_files)
        for filepath in local_files:
            run_log.record_file(_process_file(filepath, engine, summary))

    except Exception as exc:
        run_log.finish(summary, error=f"{type(exc).__name__}: {exc}")
        raise

    run_log.finish(summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument(
        "--source-dir",
        type=Path,
        help="Load CSVs from this directory instead of crawling NHS England.",
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Only create/upgrade the raw and ops schemas (docker/init.sql), then exit.",
    )
    args = parser.parse_args(argv)

    if args.init_db:
        ensure_schema(_get_engine())
        log.info("Database schemas are up to date.")
        return 0

    log.info("═══ PulseBoard ingestion pipeline start ═══")
    summary = run(source_dir=args.source_dir)
    _write_ci_summary(summary)

    log.info(
        "═══ Pipeline complete. %d file(s) loaded, %d row(s) inserted, "
        "%d failure(s). ═══",
        summary.files_loaded,
        summary.rows_inserted,
        len(summary.failures),
    )
    if summary.failures:
        for f in summary.failures:
            log.error("  ✗ %s", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
