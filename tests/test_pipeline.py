"""
test_pipeline.py – Tests for the scraper and loader orchestration behaviour.

These cover the properties a scheduled, unattended run depends on:
  * the crawler finds links, skips already-loaded files, and fails loudly
    when the NHS page layout changes;
  * downloads are atomic;
  * the loader is idempotent and exits non-zero on failures.

No network or PostgreSQL is needed: HTTP is faked and the loader runs
against SQLite with an attached ``raw`` schema.
"""

from pathlib import Path

import pandas as pd
import pytest
import requests
from sqlalchemy import create_engine, event, text

import fetch_nhs
import load_raw
from normalise import normalise_csv

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "nhs_csv"
BASE = "https://www.england.nhs.uk/statistics/statistical-work-areas/ae-waiting-times-and-activity/"


# ── Link discovery ───────────────────────────────────────────────────────────


def test_year_subpage_links_are_found_and_deduplicated():
    html = f"""
      <a href="{BASE}ae-attendances-and-emergency-admissions-2025-26/">25-26</a>
      <a href="{BASE}ae-attendances-and-emergency-admissions-2025-26/">dup</a>
      <a href="{BASE}weekly-ae-sitreps-2015-16/">weekly</a>
      <a href="/about-us/">unrelated</a>
    """
    links = fetch_nhs._find_year_subpage_links(html, BASE)
    assert links == [
        f"{BASE}ae-attendances-and-emergency-admissions-2025-26/",
        f"{BASE}weekly-ae-sitreps-2015-16/",
    ]


def test_csv_links_are_absolute_and_deduplicated():
    page = f"{BASE}ae-attendances-and-emergency-admissions-2025-26/"
    html = """
      <a href="/wp-content/uploads/Monthly-AE-March-2026.CSV">csv</a>
      <a href="/wp-content/uploads/Monthly-AE-March-2026.CSV">dup</a>
      <a href="/wp-content/uploads/Monthly-AE-March-2026.xls">xls</a>
    """
    assert fetch_nhs._find_csv_links(html, page) == [
        "https://www.england.nhs.uk/wp-content/uploads/Monthly-AE-March-2026.CSV"
    ]


# ── fetch_all_csvs ───────────────────────────────────────────────────────────


@pytest.fixture
def fake_site(monkeypatch, tmp_path):
    """Point the scraper at tmp_path and fake the crawl + download."""
    urls = [
        "https://example.test/Monthly-AE-January-2026.csv",
        "https://example.test/Monthly-AE-February-2026.csv",
    ]
    downloads: list[str] = []

    def fake_download(session, url, dest):
        downloads.append(url)
        dest.write_text("stub")

    monkeypatch.setattr(fetch_nhs, "RAW_DATA_DIR", tmp_path)
    monkeypatch.setattr(fetch_nhs, "_DOWNLOAD_DELAY_S", 0)
    monkeypatch.setattr(fetch_nhs, "_collect_all_csv_urls", lambda s, b: list(urls))
    monkeypatch.setattr(fetch_nhs, "_download_file", fake_download)
    return urls, downloads


def test_fetch_skips_files_already_loaded(fake_site, tmp_path):
    urls, downloads = fake_site
    result = fetch_nhs.fetch_all_csvs(skip_filenames={"Monthly-AE-January-2026.csv"})
    assert downloads == [urls[1]]
    assert result.paths == [tmp_path / "Monthly-AE-February-2026.csv"]
    assert result.failed_urls == []


def test_fetch_records_failed_downloads(fake_site, monkeypatch):
    urls, _ = fake_site

    def boom(session, url, dest):
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(fetch_nhs, "_download_file", boom)
    result = fetch_nhs.fetch_all_csvs()
    assert result.paths == []
    assert result.failed_urls == urls


def test_fetch_raises_when_no_csv_links(monkeypatch):
    monkeypatch.setattr(fetch_nhs, "_collect_all_csv_urls", lambda s, b: [])
    with pytest.raises(fetch_nhs.NoCsvLinksFound):
        fetch_nhs.fetch_all_csvs()


def test_interrupted_download_leaves_no_partial_file(tmp_path):
    class FlakyResponse:
        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield b"Period,Org Code\n"
            raise requests.ConnectionError("connection reset mid-stream")

    class FakeSession:
        def get(self, url, **kwargs):
            return FlakyResponse()

    dest = tmp_path / "Monthly-AE-March-2026.csv"
    with pytest.raises(requests.ConnectionError):
        fetch_nhs._download_file(FakeSession(), "https://example.test/x.csv", dest)
    assert list(tmp_path.iterdir()) == []


# ── Fixtures normalise cleanly (same files CI loads into PostgreSQL) ─────────

# March 2026 deliberately omits RXX (and RJ1's attendances collapse) so CI can
# check the dbt anomaly models detect a missing trust and a sudden drop.
EXPECTED_TRUSTS = {
    "fixture-era1-2017-03.csv": ["RA9", "RJ1", "RXX"],
    "fixture-era2-2018-12.csv": ["RA9", "RJ1", "RXX"],
    "fixture-era3-2026-01.csv": ["RA9", "RJ1", "RXX"],
    "fixture-era3-2026-02.csv": ["RA9", "RJ1", "RXX"],
    "fixture-era3-2026-03-anomalies.csv": ["RA9", "RJ1"],
}
FIXTURE_ROWS = sum(len(v) for v in EXPECTED_TRUSTS.values())  # 14


def test_fixture_list_is_complete():
    assert {p.name for p in FIXTURE_DIR.glob("*.csv")} == set(EXPECTED_TRUSTS)


@pytest.mark.parametrize("name", sorted(EXPECTED_TRUSTS))
def test_ci_fixtures_normalise(name):
    df = normalise_csv(FIXTURE_DIR / name)
    assert sorted(df["org_code"]) == EXPECTED_TRUSTS[name]
    att = pd.to_numeric(df["type1_att"])
    within = pd.to_numeric(df["type1_4hr"])
    assert ((within >= 0) & (within <= att)).all()


# ── Loader: idempotency, exit codes and run metadata ─────────────────────────

_SQLITE_DDL = [
    "CREATE TABLE raw.ae_attendances ("
    " _ingested_at TEXT, _source_file TEXT, period TEXT,"
    " org_code TEXT, org_name TEXT,"
    " type1_att TEXT, type1_4hr TEXT, type2_att TEXT, type2_4hr TEXT,"
    " other_att TEXT, other_4hr TEXT)",
    "CREATE TABLE ops.pipeline_runs ("
    " run_id TEXT PRIMARY KEY, pipeline_run_id TEXT NOT NULL, started_at TEXT NOT NULL,"
    " finished_at TEXT, status TEXT NOT NULL, mode TEXT NOT NULL, trigger TEXT,"
    " git_sha TEXT, files_seen INTEGER, files_loaded INTEGER, files_skipped INTEGER,"
    " rows_inserted INTEGER, failure_count INTEGER, failures TEXT, error TEXT)",
    "CREATE TABLE ops.file_loads ("
    " run_id TEXT NOT NULL, source_file TEXT NOT NULL, processed_at TEXT NOT NULL,"
    " status TEXT NOT NULL, era TEXT, header_fingerprint TEXT, unmapped_columns TEXT,"
    " rows_read INTEGER, rows_dropped INTEGER, rows_loaded INTEGER, trusts INTEGER,"
    " total_attendances INTEGER, periods TEXT, error TEXT)",
]


@pytest.fixture
def sqlite_engine(monkeypatch, tmp_path):
    """SQLite engine with ``raw`` and ``ops`` schemas mirroring docker/init.sql."""
    engine = create_engine(f"sqlite:///{tmp_path / 'main.db'}")

    @event.listens_for(engine, "connect")
    def attach_schemas(dbapi_conn, _):
        dbapi_conn.execute(f"ATTACH DATABASE '{tmp_path / 'raw.db'}' AS raw")
        dbapi_conn.execute(f"ATTACH DATABASE '{tmp_path / 'ops.db'}' AS ops")

    with engine.begin() as conn:
        for ddl in _SQLITE_DDL:
            conn.execute(text(ddl))
    monkeypatch.setattr(load_raw, "_get_engine", lambda: engine)
    monkeypatch.delenv("PIPELINE_RUN_ID", raising=False)
    return engine


def _row_count(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT COUNT(*) FROM raw.ae_attendances")).scalar()


def _query(engine, sql: str) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql))]


def test_loader_is_idempotent(sqlite_engine):
    first = load_raw.run(source_dir=FIXTURE_DIR)
    assert first.files_loaded == 5
    assert first.rows_inserted == FIXTURE_ROWS
    assert _row_count(sqlite_engine) == FIXTURE_ROWS

    second = load_raw.run(source_dir=FIXTURE_DIR)
    assert second.rows_inserted == 0
    assert second.files_skipped == 5
    assert _row_count(sqlite_engine) == FIXTURE_ROWS

    assert load_raw.loaded_source_files(sqlite_engine) == set(EXPECTED_TRUSTS)


def test_failed_load_rolls_back_so_file_is_retried(sqlite_engine, monkeypatch):
    """A crash after rows are written must not leave the file marked loaded."""
    original_to_sql = pd.DataFrame.to_sql

    def to_sql_then_crash(self, *args, **kwargs):
        original_to_sql(self, *args, **kwargs)
        raise RuntimeError("connection lost after insert")

    monkeypatch.setattr(pd.DataFrame, "to_sql", to_sql_then_crash)
    path = FIXTURE_DIR / "fixture-era3-2026-01.csv"
    with pytest.raises(RuntimeError):
        load_raw.load_to_raw(normalise_csv(path), source_file=path.name)
    assert _row_count(sqlite_engine) == 0

    monkeypatch.setattr(pd.DataFrame, "to_sql", original_to_sql)
    assert load_raw.load_to_raw(normalise_csv(path), source_file=path.name) == 3


def test_main_exits_nonzero_on_schema_drift(sqlite_engine, tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "good.csv").write_bytes((FIXTURE_DIR / "fixture-era3-2026-01.csv").read_bytes())
    # A header layout NHS has never used: no alias matches.
    (src / "new-format.csv").write_text(
        "Reporting Month,Provider Code,Arrivals Type 1,Seen Within Target Type 1\n"
        "2026-04,RJ1,1000,900\n"
    )
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    assert load_raw.main(["--source-dir", str(src)]) == 1
    # The good file still loads; the bad one is reported, not swallowed,
    # and none of its rows reach the raw table.
    assert _row_count(sqlite_engine) == 3
    assert "process: new-format.csv" in summary_file.read_text()

    [bad] = _query(sqlite_engine, "SELECT * FROM ops.file_loads WHERE source_file = 'new-format.csv'")
    assert bad["status"] == "failed"
    assert bad["era"] == "unknown"
    assert "SchemaDriftError" in bad["error"]
    assert "arrivals type 1" in bad["unmapped_columns"]


def test_main_exits_zero_on_clean_run(sqlite_engine):
    assert load_raw.main(["--source-dir", str(FIXTURE_DIR)]) == 0


def test_run_metadata_is_recorded(sqlite_engine, monkeypatch):
    monkeypatch.setenv("PIPELINE_RUN_ID", "gh-123-1")
    load_raw.run(source_dir=FIXTURE_DIR)
    load_raw.run(source_dir=FIXTURE_DIR)

    runs = _query(sqlite_engine, "SELECT * FROM ops.pipeline_runs ORDER BY started_at")
    assert [r["status"] for r in runs] == ["success", "success"]
    assert [r["rows_inserted"] for r in runs] == [FIXTURE_ROWS, 0]
    assert {r["pipeline_run_id"] for r in runs} == {"gh-123-1"}
    assert all(r["finished_at"] for r in runs)

    files = _query(
        sqlite_engine,
        "SELECT * FROM ops.file_loads WHERE run_id = '%s' ORDER BY source_file" % runs[0]["run_id"],
    )
    assert [f["status"] for f in files] == ["loaded"] * 5
    assert {f["source_file"]: f["era"] for f in files} == {
        "fixture-era1-2017-03.csv": "era1",
        "fixture-era2-2018-12.csv": "era2",
        "fixture-era3-2026-01.csv": "era3",
        "fixture-era3-2026-02.csv": "era3",
        "fixture-era3-2026-03-anomalies.csv": "era3",
    }
    era1 = files[0]
    assert era1["rows_dropped"] == 2          # repeated header row + TOTAL row
    assert era1["trusts"] == 3
    assert era1["total_attendances"] == 5200 + 1400 + 14100 + 820 + 3900 + 6100 + 0 + 900
    # Same layout → same fingerprint; different era → different fingerprint.
    fps = {f["source_file"]: f["header_fingerprint"] for f in files}
    assert fps["fixture-era3-2026-01.csv"] == fps["fixture-era3-2026-02.csv"]
    assert fps["fixture-era1-2017-03.csv"] != fps["fixture-era3-2026-01.csv"]

    second_run = _query(
        sqlite_engine,
        "SELECT status FROM ops.file_loads WHERE run_id = '%s'" % runs[1]["run_id"],
    )
    assert {f["status"] for f in second_run} == {"already_loaded"}


def test_crashed_run_is_recorded_as_failed(sqlite_engine, monkeypatch):
    def no_links(**kwargs):
        raise fetch_nhs.NoCsvLinksFound("layout changed")

    monkeypatch.setattr(load_raw, "fetch_all_csvs", no_links)
    with pytest.raises(fetch_nhs.NoCsvLinksFound):
        load_raw.run()

    [run] = _query(sqlite_engine, "SELECT * FROM ops.pipeline_runs")
    assert run["status"] == "failed"
    assert run["mode"] == "crawl"
    assert "NoCsvLinksFound: layout changed" in run["error"]
    assert run["finished_at"]


def test_download_failures_are_recorded(sqlite_engine, monkeypatch):
    monkeypatch.setattr(
        load_raw,
        "fetch_all_csvs",
        lambda **kw: fetch_nhs.FetchResult(
            paths=[], failed_urls=["https://example.test/Monthly-AE-April-2026.csv"]
        ),
    )
    summary = load_raw.run()
    assert summary.failures == ["download: https://example.test/Monthly-AE-April-2026.csv"]
    [f] = _query(sqlite_engine, "SELECT * FROM ops.file_loads")
    assert (f["source_file"], f["status"]) == ("Monthly-AE-April-2026.csv", "download_failed")
