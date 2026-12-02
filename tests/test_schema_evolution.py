"""
test_schema_evolution.py – Contract tests for the three NHS CSV header eras.

These pin down the guarantees described in docs/schema-evolution.md:
  1. The alias map is unambiguous (no header claimed by two eras).
  2. Every era maps onto the full set of canonical measures.
  3. The same underlying numbers, published in any era's format, normalise
     to identical rows (the over→within conversion is exact).
  4. Era detection and header fingerprints are stable.
  5. An unrecognised layout fails loudly instead of loading NULLs.
"""

from pathlib import Path

import pandas as pd
import pytest

from config import COLUMN_ALIASES, ERA_ALIASES, SHARED_ALIASES
from normalise import (
    OUTPUT_COLUMNS,
    SchemaDriftError,
    detect_era,
    header_fingerprint,
    normalise_csv,
    normalise_csv_with_report,
)

MEASURES_WITHIN = {"type1_att", "type1_4hr", "type2_att", "type2_4hr", "other_att", "other_4hr"}
MEASURES_OVER = {"type1_att", "type1_over4hr", "type2_att", "type2_over4hr", "other_att", "other_over4hr"}


# ── 1–2. Alias map structure ─────────────────────────────────────────────────


def test_no_header_is_claimed_by_two_eras():
    seen: dict[str, str] = {h: "shared" for h in SHARED_ALIASES}
    for era, aliases in ERA_ALIASES.items():
        for header in aliases:
            assert header not in seen, f"{header!r} in both {seen[header]} and {era}"
            seen[header] = era
    assert len(seen) == len(COLUMN_ALIASES)


def test_alias_keys_are_normalised():
    for header in COLUMN_ALIASES:
        assert header == header.strip().lower(), header


@pytest.mark.parametrize(
    "era, expected",
    [("era1", MEASURES_WITHIN), ("era2", MEASURES_OVER), ("era3", MEASURES_OVER)],
)
def test_each_era_covers_all_measures(era, expected):
    assert set(ERA_ALIASES[era].values()) == expected


# ── 3. Cross-era equivalence ─────────────────────────────────────────────────

# One trust-month: attendances and breaches per department type.
ATT = {"type1": 1000, "type2": 50, "other": 200}
OVER = {"type1": 120, "type2": 5, "other": 4}

ERA_FILES = {
    "era1": (
        "Period,Org Code,Org name,"
        "Type 1 Departments - Major A&E - Total Attendances,"
        "Type 1 Departments - Major A&E - Number of attendances within 4 hours,"
        "Type 2 Departments - Single Specialty A&E - Total Attendances,"
        "Type 2 Departments - Single Specialty A&E - Number of attendances within 4 hours,"
        "Other A&E Departments - Total Attendances,"
        "Other A&E Departments - Number of attendances within 4 hours\n"
        f"March 2026,RJ1,Trust,{ATT['type1']},{ATT['type1'] - OVER['type1']},"
        f"{ATT['type2']},{ATT['type2'] - OVER['type2']},"
        f"{ATT['other']},{ATT['other'] - OVER['other']}\n"
    ),
    "era2": (
        "Period,Org Code,Parent Org,Org name,"
        "Number of A&E attendances Type 1,Number of A&E attendances Type 2,"
        "Number of A&E attendances Other A&E Department,"
        "Number of attendances over 4hrs Type 1,Number of attendances over 4hrs Type 2,"
        "Number of attendances over 4hrs Other A&E Department\n"
        f"March 2026,RJ1,Region,Trust,{ATT['type1']},{ATT['type2']},{ATT['other']},"
        f"{OVER['type1']},{OVER['type2']},{OVER['other']}\n"
    ),
    "era3": (
        "Period,Org Code,Parent Org,Org name,"
        "A&E attendances Type 1,A&E attendances Type 2,"
        "A&E attendances Other A&E Department,"
        "A&E attendances Booked Appointments Type 1,"
        "Attendances over 4hrs Type 1,Attendances over 4hrs Type 2,"
        "Attendances over 4hrs Other Department\n"
        f"March 2026,RJ1,Region,Trust,{ATT['type1']},{ATT['type2']},{ATT['other']},7,"
        f"{OVER['type1']},{OVER['type2']},{OVER['other']}\n"
    ),
}


@pytest.fixture
def era_paths(tmp_path) -> dict[str, Path]:
    paths = {}
    for era, content in ERA_FILES.items():
        paths[era] = tmp_path / f"{era}.csv"
        paths[era].write_text(content, encoding="utf-8")
    return paths


def test_same_numbers_normalise_identically_in_every_era(era_paths):
    measures = [c for c in OUTPUT_COLUMNS if c not in ("org_name",)]
    frames = {era: normalise_csv(p)[measures] for era, p in era_paths.items()}
    expected = pd.DataFrame([{
        "period": "March 2026",
        "org_code": "RJ1",
        "type1_att": "1000", "type1_4hr": "880",
        "type2_att": "50", "type2_4hr": "45",
        "other_att": "200", "other_4hr": "196",
    }])[measures]
    for era, df in frames.items():
        pd.testing.assert_frame_equal(df, expected, obj=era)


# ── 4. Detection and fingerprints ────────────────────────────────────────────


def test_era_is_detected_for_each_format(era_paths):
    for era, path in era_paths.items():
        _, report = normalise_csv_with_report(path)
        assert report.era == era


def test_detect_era_unknown_when_nothing_matches():
    assert detect_era(["period", "org code", "something new"]) == "unknown"


def test_fingerprint_ignores_case_and_padding_but_not_layout(tmp_path):
    a = tmp_path / "a.csv"
    b = tmp_path / "b.csv"
    a.write_text(ERA_FILES["era3"])
    header, rest = ERA_FILES["era3"].split("\n", 1)
    b.write_text(",".join(f"  {h.upper()} " for h in header.split(",")) + "\n" + rest)
    assert normalise_csv_with_report(a)[1].header_fingerprint == \
        normalise_csv_with_report(b)[1].header_fingerprint
    assert header_fingerprint(["a", "b"]) != header_fingerprint(["b", "a"])


def test_ignored_headers_are_reported_as_unmapped(era_paths):
    _, report = normalise_csv_with_report(era_paths["era3"])
    assert report.unmapped_columns == ["parent org", "a&e attendances booked appointments type 1"]


# ── 5. Drift guard ───────────────────────────────────────────────────────────


def test_renamed_measure_column_raises_schema_drift(tmp_path):
    # Era 3 file where NHS renamed "Attendances over 4hrs Type 1".
    content = ERA_FILES["era3"].replace("Attendances over 4hrs Type 1", "Breaches Type 1")
    path = tmp_path / "renamed.csv"
    path.write_text(content)
    with pytest.raises(SchemaDriftError) as exc_info:
        normalise_csv(path)
    assert "type1_4hr" in str(exc_info.value)
    assert exc_info.value.report.era == "era3"
    assert "breaches type 1" in exc_info.value.report.unmapped_columns
