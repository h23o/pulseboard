# CI fixture CSVs

Synthetic NHS A&E files (made-up figures) used by CI to exercise the real
loader and dbt models against PostgreSQL without hitting the NHS website.

| File | Covers |
|---|---|
| `fixture-era1-2017-03.csv` | Era 1 "within 4 hours" headers, latin-1 encoding, header row repeated mid-file, national TOTAL row |
| `fixture-era2-2018-12.csv` | Era 2 "Number of … over 4hrs" headers, `-` null markers |
| `fixture-era3-2026-01.csv` | Era 3 headers, blank trailing row |
| `fixture-era3-2026-02.csv` | Era 3 headers (second month, for window functions) |
| `fixture-era3-2026-03-anomalies.csv` | Drift detection: RXX is **missing** and RJ1's attendances **drop ~65 %** |

The first four files each yield 3 trusts (RA9, RJ1, RXX); the anomaly month
yields 2, so the mart holds 14 rows across 5 months. CI asserts this, along
with the detected eras in `ops.file_loads`, exactly two rows in
`monitoring.dq_trust_anomalies` (RJ1 `attendance_drop`, RXX
`missing_from_month`), and one warn-level test recorded in `ops.dbt_results`.

Do not load these into a real database: the `fixture-` names keep them from
colliding with real NHS filenames (the loader's idempotency key), but the rows
would still pollute the marts.
