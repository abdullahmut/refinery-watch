# 038: Which FIRMS data, and how history is loaded

Date: 2026-11-12

## Context

NASA FIRMS serves VIIRS active-fire detections from three satellites. Each has a near-real-time
product (NRT) and, after a lag of some months, a standard product (SP). A baseline needs 90 days of
history before the first score, and the research needs a year. Backfilled rows are inserted today,
so their `known_at` says nothing about when the data could first have been seen.

## Options

- All three satellites. NOAA-21 has a shorter history than the other two, so the detection rate
  would change partway through a baseline.
- Suomi NPP and NOAA-20 only, SP where it exists and NRT after, one product per satellite per day.
- The FIRMS bulk archive by email request. That is a manual download outside the fetcher, with no
  robots or rate checks.

## Decision

Suomi NPP and NOAA-20, through the FIRMS area API, by the shared fetcher. The backfill reads the
FIRMS data availability list first and asks for SP up to its last date, then NRT. For each plant,
day and satellite, SP is used if it was fetched, otherwise NRT. A day is scored only when both
satellites were fetched for it. Backfilled `flare_day` rows set `backfilled = true` and
`available_at` to the last detection time that day plus 3 hours, a stated assumption about NRT
latency. Live rows set `available_at = known_at`. Backfilled rows never raise an alert.

## Consequences

The baseline compares like with like. The research can measure lead time on history, but those
lead times rest on the 3-hour assumption, and the write-up says so. The backfill is about 1,500
requests for a year and resumes where it stopped, so the operator runs it in short batches. Adding
NOAA-21 later is a new satellite value and a fresh baseline, which needs its own record.

## Amendment, 2026-12-01: NOAA-21 replaces Suomi NPP

S-NPP NRT ended on 2 Nov 2026, so the live fetch could no longer score a day on the pair above.
The live fetch now asks for NOAA-20 and NOAA-21 NRT. A UTC day from 2 Nov 2026 on is scored on
NOAA-20 and NOAA-21. A day before it is still scored on S-NPP and NOAA-20, so the backfill and the
event study keep the S-NPP and NOAA-20 standard products for history. The backfill asks for S-NPP
only up to 1 Nov 2026 and for NOAA-21 only from 2 Nov 2026.

The date is in two places, `flare.firms.NOAA21_FROM` and the SQL function `flare_satellites`
(migration r0012), and a test checks they agree. `flare_day_figures` counts only coverage from the
day's pair, so extra coverage from a third satellite does not stop a day being scored.

There is no fresh baseline. For 90 days after the change a baseline mixes days scored on the old
pair with days on the new one. Both pairs carry the same VIIRS instrument and 375 m product, so
the rate should move little, but this has not been measured. The research figures do not yet
split days before and after the change.
