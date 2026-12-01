# 059: The flare event study scores offline, in Python

Date: 2026-12-01

## Context

The event study checks the flare score against the golden set on FIRMS history. Record 039 says
all of the score's arithmetic is SQL: `flare_day_figures`, `flare_baseline` and `flare_day_write`
(migrations r0009 and r0012). The study runs on the laptop from cached FIRMS replies, and there is
no database there by default.

## Options

- Repeat the score in Python in `flare/study.py`. It runs anywhere, but there are now two copies
  of the score, and they can drift apart.
- Load the cached replies into a throwaway local Postgres, migrate it, and call
  `flare_day_write`. One copy of the score, but the study then needs Docker or a local Postgres,
  a migrated schema, seeded refineries, footprints, raw document rows and a job run before it can
  score a day. That is far more setup than one command with a key, and more places to fail.

## Decision

The first. `flare/study.py` repeats the r0009 and r0012 score in Python, so the study runs
without a database. It rounds FRP to two places and coordinates to five on the way in, as the
`flare_detection` columns do.

The guard is the parity test, `tests/db/test_flare_study_parity.py`. It loads one scenario into
the test database, scores it with `flare_day_write`, scores the same input with `study.py`, and
compares each day's detection count, FRP sum, products, x, baseline median, MAD, baseline day
count, z and `available_at`. The scenario has gaps, several detections a day, duplicate rows,
FRP that needs rounding, SP over NRT and the switch to NOAA-21 on 2 Nov 2026.

A second test hashes the source of the three SQL functions as `pg_proc` holds it and compares it
with `study.SCORE_SQL_SHA256`, so a change to the SQL score fails loudly even if the scenario
misses it. Any change to the SQL score must change `study.py`, its `SCORE_VERSION`,
`SCORE_SQL_SHA256` and the parity test in the same commit. The new `SCORE_VERSION` makes the study score saved plants again.

The throwaway Postgres route is rejected for now because of the setup it needs. It is the
better choice if the study becomes a regular job, or if the score grows past what one parity
test can pin down.

## Consequences

The study runs with one command and needs only a FIRMS key. The score now has two copies, held
together by one test and the rule above. A reviewer who changes the SQL score has to find
`study.py`; record 039 points here. To undo, delete the Python score and run the study against a
local database.
