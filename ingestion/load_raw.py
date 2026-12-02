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

Usage
─────
    python ingestion/load_raw.py                      # crawl NHS site → load
    python ingestion/load_raw.py --source-dir DIR     # load local CSVs only
"""

import argparse
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from config import DB_URL
from fetch_nhs import fetch_all_csvs
from normalise import normalise_csv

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


def run(source_dir: Path | None = None) -> RunSummary:
    """
    End-to-end pipeline: fetch CSVs → normalise → load to raw.

    1. Without *source_dir*: crawls NHS England via ``fetch_all_csvs``,
       skipping files that are already in raw.ae_attendances so that a fresh
       CI runner only downloads newly published files.
       With *source_dir*: loads every ``*.csv`` in that directory instead
       (used by CI with test fixtures, and for manual backfills).
    2. For each file, calls ``normalise_csv`` to clean it.
    3. Calls ``load_to_raw`` to insert into raw.ae_attendances.
    """
    summary = RunSummary()
    engine = _get_engine()

    if source_dir is not None:
        local_files = sorted(source_dir.glob("*.csv"))
        log.info("Loading %d local CSV file(s) from %s", len(local_files), source_dir)
    else:
        fetched = fetch_all_csvs(skip_filenames=loaded_source_files(engine))
        local_files = fetched.paths
        summary.failures += [f"download: {u}" for u in fetched.failed_urls]

    summary.files_seen = len(local_files)

    for filepath in local_files:
        try:
            df = normalise_csv(filepath)
            if df.empty:
                log.warning("Empty DataFrame from %s – skipping.", filepath.name)
                summary.files_skipped += 1
                continue
            inserted = load_to_raw(df, source_file=filepath.name, engine=engine)
        except Exception as exc:
            log.error("Failed to process %s: %s", filepath.name, exc, exc_info=True)
            summary.failures.append(f"process: {filepath.name}")
            continue

        if inserted:
            summary.files_loaded += 1
            summary.rows_inserted += inserted
        else:
            summary.files_skipped += 1

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument(
        "--source-dir",
        type=Path,
        help="Load CSVs from this directory instead of crawling NHS England.",
    )
    args = parser.parse_args(argv)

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
