# 031: Which Droplet runs which job

Date: 2026-11-11

## Context

Three Droplets: ingest with 512 MB, app with 1 GB, and data with 1 GB that holds Postgres. Fetch
jobs use about 70 to 100 MB each, extraction about 100 to 150 MB, and the note about 120 to 150 MB.
After the OS, Docker and fail2ban, ingest is expected to have about 250 MB free. Extraction and the
note both call the model API under the same spend lock. The note runs at 02:00 UTC and must not
wait behind other work.

## Options

- Ingest runs fetch and extraction, app runs the note. Fetch and extraction share one lock on
  ingest, so extraction delays fetches. A 150 MB job leaves almost no headroom on 512 MB. The model
  key would sit on two boxes.
- Ingest runs fetch only. App runs extraction and the note, each with its own lock. App has room
  for both at once.
- Everything on app. Ingest would sit idle, and the box that fetches arbitrary web pages would be
  the box that holds the model key.

## Decision

Ingest runs the four fetch jobs, one at a time behind one lock. App runs extraction and the note,
each behind its own lock, so the note never waits for an extraction run. The note runs at 02:00
UTC, with retries at 02:20 and 03:00 that do nothing once it is sent. Fetch and extraction do not
start in hour 01, so they stay clear of the note's cut-off. Data runs only the nightly backup, as a
host script. Each job container has a memory limit: 192 MB on ingest and 256 MB on app. This puts
the note on the same box as extraction, as the note design proposes.

## Consequences

The model and mail keys live only on app. Ingest, which follows GDELT leads to any news site, never
holds them. A new document waits at most an hour for extraction, and up to two hours around 01:00.
Ingest keeps its headroom for the fetch jobs and image pulls. To undo, move the extraction and note
lines together to another box's crontab and move the keys. The image and the commands are the same
on every box.

## Amendment, 2026-12-01

The ingest Droplet moved from 512 MB to 1 GB (record 056). Job placement and the 192 MB and 256 MB
container limits do not change.

Ingest now runs three fetch jobs. `gdelt_doc` is off the crontab until its source is cleared in
`data/sources.csv`; the runbook's "Scheduled jobs and pings" section says how to add it back.
