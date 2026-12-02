# Schema evolution: unifying three NHS CSV eras

NHS England has published the monthly A&E files in three header layouts, with
no versioning. Between the first and second layouts, the 4-hour
measure also **reversed meaning**: it went from attendances *within* 4 hours
(successes) to attendances *over* 4 hours (breaches). A naive loader either
crashes on unknown headers or, worse, loads them as NULLs or with the 4-hour
rate inverted, and nothing errors.

This note explains how PulseBoard maps every era onto one canonical schema,
where each concern is handled, how the mapping is tested, and what happens
when NHS England changes the format again.

---

## The three eras

| | Era 1 | Era 2 | Era 3 |
|---|---|---|---|
| **Months** | pre-2018 extracts (not linked from the current NHS pages) | Apr 2018 – Mar 2020 | Apr 2020 – present |
| **Type 1 attendances header** | `Type 1 Departments - Major A&E - Total Attendances` | `Number of A&E attendances Type 1` | `A&E attendances Type 1` |
| **Type 1 4-hour header** | `Type 1 Departments - Major A&E - Number of attendances within 4 hours` | `Number of attendances over 4hrs Type 1` | `Attendances over 4hrs Type 1` |
| **4-hour measure means** | attendances **within** 4 h (successes) | attendances **over** 4 h (breaches) | attendances **over** 4 h (breaches) |
| **Other quirks** | latin-1 encoding, header row repeated mid-file | first "over 4hrs" layout | extra columns (`Parent Org`, booked appointments, …) that the pipeline ignores |

In every era, files can contain national total rows and use `-` (or blanks)
for missing values.

Each era also has several spelling variants (e.g. `Major A&E - Total
Attendances`). The full list lives in
[`ingestion/config.py`](../ingestion/config.py), grouped by era in
`ERA_ALIASES`, with identifier columns (`Org Code`, `Period`, …) in
`SHARED_ALIASES`.

The `Period` value comes in two formats, `MSitAE-MARCH-2026` and `March 2019`.
These vary independently of the header era, so they are handled separately
(in dbt, below). Every file in the current archive uses the `MSitAE-` form.

### What the current archive actually contains

From `monitoring.schema_versions` after a full load of the October 2026
release (103 files, April 2018 – October 2026):

| Era | Header fingerprint | Months | Files | What differs |
|---|---|---|---|---|
| era2 | `82d26164a46b` | Apr 2018 – Mar 2020 | 24 | "Number of … over 4hrs" headers |
| era3 | `c5182b8befae` | Apr 2020 – Jul 2020 | 4 | First Era 3 wording |
| era3 | `c104524230b2` | Aug 2020 – present | 74 | Adds booked-appointment columns (ignored) |
| era3 | `d578e735f91e` | Sep 2024 | 1 | Stray trailing columns (`unnamed: 22…26`, `a`) |

So there are four physical layouts but only two semantic eras in the live
archive. The fingerprint registry tells layouts apart even when alias mapping
treats them the same, which is how the malformed September 2024 file was
spotted. It loaded correctly because its required columns were intact. No
Era 1 file is linked from the current NHS pages. Era 1 support is kept, and
covered by a fixture, for older extracts loaded with `--source-dir`.

---

## How a file is mapped

```mermaid
flowchart TD
    A["Raw CSV (any era)"] --> B["Decode<br/>utf-8 → utf-8-sig → latin-1 → cp1252"]
    B --> C["Normalise header names<br/>strip + lower-case"]
    C --> D["Alias lookup<br/>SHARED_ALIASES + ERA_ALIASES"]
    D -->|"era 1: *_4hr (within)"| F
    D -->|"era 2/3: *_over4hr (breaches)"| E["Convert per row<br/>within = attendances − over"]
    E --> F{"Required columns present?<br/>period, org_code,<br/>type1_att, type1_4hr"}
    F -->|no| X["SchemaDriftError<br/>file not loaded, run fails,<br/>recorded in ops.file_loads"]
    F -->|yes| G["Drop header / total / blank rows<br/>null markers → NULL"]
    G --> H["9 canonical TEXT columns"]
    H --> I[("raw.ae_attendances")]
    I --> J["dbt: stg_ae_attendances<br/>period → month_date, casts"]
    J --> K[("marts.fct_ae_performance")]

    C -.-> R["NormaliseReport<br/>era · header fingerprint · unmapped headers"]
    R -.-> O[("ops.file_loads")]
    O -.-> S["monitoring.schema_versions"]
```

The canonical schema that every era maps to:

| Column | Meaning (identical for every era) |
|---|---|
| `period` | Reporting month as published (parsed later) |
| `org_code` | ODS organisation code, upper-cased |
| `org_name` | Trust name as published |
| `type1_att`, `type1_4hr` | Type 1 (major A&E) attendances / attendances **within** 4 h |
| `type2_att`, `type2_4hr` | Type 2 (single-specialty) attendances / within 4 h |
| `other_att`, `other_4hr` | Other A&E (UTC, walk-in) attendances / within 4 h |

The Era 1 meaning ("within") is kept as canonical. Eras 2 and 3 are converted
on the way in, so **the raw table has one meaning for every row**, whichever
file it came from.

---

## Where each concern lives

The rule is **map early, type late**. Structural differences (which column is
which, what the measure means) are resolved in Python before loading, because
the raw table has fixed columns. Value parsing (dates, integers) is left to
dbt, so a bad value shows up as a failed test, not a failed load.

| Concern | Handled in | Why there |
|---|---|---|
| Header variants | `config.ERA_ALIASES` → `normalise._normalise_column_names` | Raw table has fixed columns; must be resolved before insert |
| Over → within reversal | `normalise._convert_over4hr_to_within` | Needs both values from the same row; done once so raw has a single meaning |
| Unknown layout | `normalise` raises `SchemaDriftError` | Fail before loading NULLs that look like real data |
| Encodings | `normalise._try_read_csv` | Must happen before parsing |
| Header / total / blank rows | `normalise._drop_non_data_rows`, and again in `stg_ae_attendances` | Two safety nets; the count dropped is recorded per file |
| `-` and other null markers | `normalise` and `nullif(…, '-')` in staging | Same |
| Period formats | `stg_ae_attendances` (regex `CASE`) | Raw keeps the published string for audit; a parse failure becomes a NULL caught by `not_null` |
| Type casting | `stg_ae_attendances` | Raw is TEXT, so a malformed number can't block ingestion |

---

## How it is tested

| Layer | Test | Catches |
|---|---|---|
| Alias map contract | [`tests/test_schema_evolution.py`](../tests/test_schema_evolution.py): no header claimed by two eras, every era maps to all six measures, keys are normalised | A new alias that silently changes another era's mapping |
| **Cross-era equivalence** | Same trust-month published in Era 1, 2 and 3 format → **identical** normalised rows | Wrong over→within arithmetic, a measure mapped to the wrong column |
| Drift guard | A renamed measure column raises `SchemaDriftError` with the era and unmapped headers | Loading NULLs from an unrecognised layout |
| Per-era quirks | [`tests/test_ingestion.py`](../tests/test_ingestion.py): dashes, repeated headers, latin-1 | Regressions in cleaning |
| Real database | CI loads [one fixture per era](../tests/fixtures/nhs_csv/) through the real loader into PostgreSQL, then runs `dbt build`; it asserts `ops.file_loads` detected `era1:1, era2:1, era3:3` | Anything that only breaks against Postgres or dbt |
| dbt data tests | `not_null(month_date)`, `unique(month_date, org_code)`, 4-hour % in [0, 100] | Unparsed periods, duplicates, conversion overflow |
| Runtime monitoring | `monitoring.schema_versions`, `dq_trust_anomalies` (`performance_swing`), test `ops_no_unknown_schema_in_latest_run` | Format changes in production (see below) |

---

## When NHS England changes the format again

| Change | What happens |
|---|---|
| A required column is renamed or removed | `SchemaDriftError`: the file is not loaded and the run fails. `ops.file_loads` records `era`, `header_fingerprint`, `unmapped_columns` and the error. `schema_versions` shows a new fingerprint with `failed_loads > 0`. |
| New optional columns are added | The file loads normally. A new fingerprint appears in `schema_versions`, with the new headers in `unmapped_columns`, for information. |
| `Period` format changes | `month_date` is NULL, so the `not_null` test fails `dbt build`. |
| **Same headers, reversed meaning** (e.g. "within" quietly becomes "over") | No structural check can see this. It shows up as a `performance_swing` for most trusts in `monitoring.dq_trust_anomalies` and a jump in `national_4hr_pct_weighted` in `dq_monthly_metrics`. Treat a month where most trusts swing together as a likely format change. |

Failed files are never marked as loaded (the per-file transaction rolls back),
so once the mapping is fixed, the next scheduled run picks them up
automatically.

### Runbook: adding Era 4

1. **Find the new headers**
   ```sql
   select header_fingerprint, era, first_file, failed_loads, unmapped_columns
   from monitoring.schema_versions
   where era = 'unknown' or failed_loads > 0;
   ```
2. **Map them.** Add an `"era4": {…}` block to `ERA_ALIASES` in
   [`ingestion/config.py`](../ingestion/config.py). Map the 4-hour column to
   `*_4hr` if it counts successes, or to `*_over4hr` if it counts breaches.
3. **Pin it with tests.** Add the Era 4 version of the shared trust-month to
   `ERA_FILES` in `tests/test_schema_evolution.py`, so it must normalise
   identically to the other eras. Add `tests/fixtures/nhs_csv/fixture-era4-YYYY-MM.csv`,
   and update `EXPECTED_TRUSTS` in `tests/test_pipeline.py` and the expected
   counts in `.github/workflows/ci.yml`.
4. **Verify.** Run `make test`, then push. CI loads the Era 4 fixture through
   PostgreSQL and dbt.
5. **Recover.** The next scheduled run retries the failed files. Confirm with
   `select * from ops.file_loads order by processed_at desc limit 20`.
