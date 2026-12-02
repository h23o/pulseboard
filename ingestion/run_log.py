"""
run_log.py – Persist pipeline run metadata to the ops schema.

Every loader invocation writes one row to ops.pipeline_runs and one row per
processed file to ops.file_loads.  Together with ops.dbt_results (written by
dbt's on-run-end hook) this gives an append-only history of pipeline health
that the dbt monitoring models summarise.

The tables are defined in docker/init.sql; ``ensure_schema`` applies that
file so existing and hosted databases are bootstrapped automatically.
"""

import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from config import INIT_SQL_PATH

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def ensure_schema(engine: Engine) -> None:
    """Apply docker/init.sql (idempotent) on PostgreSQL; no-op elsewhere."""
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        conn.exec_driver_sql(INIT_SQL_PATH.read_text(encoding="utf-8"))


@dataclass
class FileLoad:
    """One row of ops.file_loads."""

    source_file: str
    status: str = "pending"
    era: str | None = None
    header_fingerprint: str | None = None
    unmapped_columns: list[str] | None = None
    rows_read: int | None = None
    rows_dropped: int | None = None
    rows_loaded: int | None = None
    trusts: int | None = None
    total_attendances: int | None = None
    periods: str | None = None
    error: str | None = None

    def profile(self, df: pd.DataFrame) -> None:
        """Record trust count, total attendances and periods from *df*."""
        self.trusts = int(df["org_code"].nunique())
        total = sum(
            pd.to_numeric(df[c], errors="coerce").sum()
            for c in ("type1_att", "type2_att", "other_att")
        )
        self.total_attendances = int(total)
        self.periods = ", ".join(sorted(df["period"].dropna().unique()))[:500]


class RunLog:
    """Writes ops.pipeline_runs / ops.file_loads rows for one loader run."""

    def __init__(self, engine: Engine, mode: str):
        self.engine = engine
        self.mode = mode
        self.run_id = uuid.uuid4().hex
        # Shared with dbt so loader and dbt results can be joined per run.
        self.pipeline_run_id = os.getenv("PIPELINE_RUN_ID") or self.run_id

    def start(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO ops.pipeline_runs "
                    "(run_id, pipeline_run_id, started_at, status, mode, trigger, git_sha) "
                    "VALUES (:run_id, :prid, :ts, 'running', :mode, :trigger, :sha)"
                ),
                {
                    "run_id": self.run_id,
                    "prid": self.pipeline_run_id,
                    "ts": _now(),
                    "mode": self.mode,
                    "trigger": os.getenv("GITHUB_EVENT_NAME", "local"),
                    "sha": os.getenv("GITHUB_SHA"),
                },
            )
        log.info("Run %s started (pipeline_run_id=%s).", self.run_id, self.pipeline_run_id)

    def record_file(self, rec: FileLoad) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO ops.file_loads "
                    "(run_id, source_file, processed_at, status, era, header_fingerprint,"
                    " unmapped_columns, rows_read, rows_dropped, rows_loaded, trusts,"
                    " total_attendances, periods, error) "
                    "VALUES (:run_id, :source_file, :ts, :status, :era, :fp, :unmapped,"
                    " :rows_read, :rows_dropped, :rows_loaded, :trusts, :total, :periods,"
                    " :error)"
                ),
                {
                    "run_id": self.run_id,
                    "source_file": rec.source_file,
                    "ts": _now(),
                    "status": rec.status,
                    "era": rec.era,
                    "fp": rec.header_fingerprint,
                    "unmapped": (
                        json.dumps(rec.unmapped_columns)
                        if rec.unmapped_columns is not None else None
                    ),
                    "rows_read": rec.rows_read,
                    "rows_dropped": rec.rows_dropped,
                    "rows_loaded": rec.rows_loaded,
                    "trusts": rec.trusts,
                    "total": rec.total_attendances,
                    "periods": rec.periods,
                    "error": rec.error[:2000] if rec.error else None,
                },
            )

    def finish(self, summary, error: str | None = None) -> None:
        """Close the run row with final counts; *summary* is a RunSummary."""
        status = "failed" if (error or summary.failures) else "success"
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE ops.pipeline_runs SET finished_at = :ts, status = :status,"
                    " files_seen = :seen, files_loaded = :loaded,"
                    " files_skipped = :skipped, rows_inserted = :rows,"
                    " failure_count = :nfail, failures = :failures, error = :error "
                    "WHERE run_id = :run_id"
                ),
                {
                    "ts": _now(),
                    "status": status,
                    "seen": summary.files_seen,
                    "loaded": summary.files_loaded,
                    "skipped": summary.files_skipped,
                    "rows": summary.rows_inserted,
                    "nfail": len(summary.failures),
                    "failures": json.dumps(summary.failures),
                    "error": error[:2000] if error else None,
                    "run_id": self.run_id,
                },
            )
        log.info("Run %s finished: %s.", self.run_id, status)
