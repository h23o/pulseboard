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


@pytest.mark.parametrize("path", sorted(FIXTURE_DIR.glob("*.csv")), ids=lambda p: p.name)
def test_ci_fixtures_normalise_to_three_trusts(path):
    df = normalise_csv(path)
    assert sorted(df["org_code"]) == ["RA9", "RJ1", "RXX"]
    att = pd.to_numeric(df["type1_att"])
    within = pd.to_numeric(df["type1_4hr"])
    assert ((within >= 0) & (within <= att)).all()


# ── Loader: idempotency and exit codes ───────────────────────────────────────


@pytest.fixture
def sqlite_engine(monkeypatch, tmp_path):
    """SQLite engine with a ``raw`` schema mirroring docker/init.sql."""
    engine = create_engine(f"sqlite:///{tmp_path / 'main.db'}")

    @event.listens_for(engine, "connect")
    def attach_raw(dbapi_conn, _):
        dbapi_conn.execute(f"ATTACH DATABASE '{tmp_path / 'raw.db'}' AS raw")

    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE raw.ae_attendances ("
            " _ingested_at TEXT, _source_file TEXT, period TEXT,"
            " org_code TEXT, org_name TEXT,"
            " type1_att TEXT, type1_4hr TEXT, type2_att TEXT, type2_4hr TEXT,"
            " other_att TEXT, other_4hr TEXT)"
        ))
    monkeypatch.setattr(load_raw, "_get_engine", lambda: engine)
    return engine


def _row_count(engine) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT COUNT(*) FROM raw.ae_attendances")).scalar()


def test_loader_is_idempotent(sqlite_engine):
    first = load_raw.run(source_dir=FIXTURE_DIR)
    assert first.files_loaded == 4
    assert first.rows_inserted == 12
    assert _row_count(sqlite_engine) == 12

    second = load_raw.run(source_dir=FIXTURE_DIR)
    assert second.rows_inserted == 0
    assert second.files_skipped == 4
    assert _row_count(sqlite_engine) == 12

    assert load_raw.loaded_source_files(sqlite_engine) == {
        p.name for p in FIXTURE_DIR.glob("*.csv")
    }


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


def test_main_exits_nonzero_when_a_file_fails(sqlite_engine, tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "good.csv").write_bytes((FIXTURE_DIR / "fixture-era3-2026-01.csv").read_bytes())
    (src / "bad.csv").write_text("x")

    def flaky_normalise(path):
        if path.name == "bad.csv":
            raise KeyError("unrecognised format")
        return normalise_csv(path)

    monkeypatch.setattr(load_raw, "normalise_csv", flaky_normalise)
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    assert load_raw.main(["--source-dir", str(src)]) == 1
    # The good file still loads; the failure is reported, not swallowed.
    assert _row_count(sqlite_engine) == 3
    assert "process: bad.csv" in summary_file.read_text()


def test_main_exits_zero_on_clean_run(sqlite_engine):
    assert load_raw.main(["--source-dir", str(FIXTURE_DIR)]) == 0
