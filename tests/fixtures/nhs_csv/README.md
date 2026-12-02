# CI fixture CSVs

Synthetic NHS A&E files (made-up figures) used by CI to exercise the real
loader and dbt models against PostgreSQL without hitting the NHS website.

| File | Covers |
|---|---|
| `fixture-era1-2017-03.csv` | Era 1 "within 4 hours" headers, latin-1 encoding, header row repeated mid-file, national TOTAL row |
| `fixture-era2-2018-12.csv` | Era 2 "Number of … over 4hrs" headers, `-` null markers |
| `fixture-era3-2026-01.csv` | Era 3 headers, blank trailing row |
| `fixture-era3-2026-02.csv` | Era 3 headers (second month, for window functions) |

Each file yields exactly 3 trusts (RA9, RJ1, RXX), so the mart should contain
12 rows across 4 months. CI asserts this.

Do not load these into a real database: the `fixture-` names keep them from
colliding with real NHS filenames (the loader's idempotency key), but the rows
would still pollute the marts.
