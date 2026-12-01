# 056: Early-warning polling, memory and storage on a 1 GB ingest box

Date: 2026-11-12

## Context

Polling every 60 seconds does not fit the ingest pattern from records 030 and 031: one cron job at a
time behind one lock, each in a 192 MB container. A GDELT fetch can hold the lock for minutes, which
would break the latency target. On the 512 MB ingest box, about 250 MB is free after the OS, Docker
and fail2ban, which does not hold a 192 MB fetch job and a poll loop at once. A 5-minute GOES archive
is about 105,000 files a year per satellite.

## Options

- A cron line every minute, each starting a container. Each start costs CPU and memory for a few
  seconds, and it still waits on the shared lock.
- One long-running poll loop on the 512 MB box, with fetch jobs cut to 144 MB and a swap file. About
  10 MB of headroom.
- One long-running poll loop, with ingest moved to the 1 GB Droplet size. About 2 USD a month more.

## Decision

The owner chose the 1 GB ingest Droplet on 2026-11-12. Platform changes the ingest size in
Terraform. No swap file and no cut to the fetch job limit: fetch jobs keep 192 MB. Records 001, 007,
015, 030, 031 and 034, docs/architecture.md and docs/specs/infra-terraform.md mention the 512 MB
ingest box, and each needs a short amendment on the same branch. The project's local working
notes also list the sizes; only the owner edits them.

One loop, `python -m refinery_watch.ew poll`, as a Compose service with `restart: unless-stopped`
and a 96 MB memory limit. It runs each poller in turn on its own interval, holds one database
connection, re-reads robots.txt hourly, and sends a Sentry check-in every 10 minutes. Memory budget
on ingest: 192 MB fetch job plus 96 MB loop, well inside 1 GB.

Memory inside the loop: one FDC file at a time, at most 5 MB, read by h5py one plant window at a
time. No full arrays. Expected peak about 70 MB with numpy and h5py loaded; a test checks it.

Storage: an FDC file is stored in R2 only when a fire pixel falls in a footprint. Every other file
leaves a scan row with its SHA-256 and no object. Expected growth: about 210,000 scan rows a year
(about 50 MB) and a few hundred stored files. The archive backfill runs on the laptop into a local
database. It never runs on ingest.

## Consequences

Early warning does not wait on the fetch lock, and the fetch jobs keep their headroom. One more
long-running process to watch, and a higher monthly bill. To undo, stop the service. Ingest stays
at 1 GB: the resize grew its disk, and a Droplet disk cannot shrink.

## Amendment, 2026-12-01

The ingest size change is in Terraform on infra/deploy and has not been applied. The poll service,
its Compose file and its Sentry check-in are not built; job pings now use Healthchecks (record
060). The amendments listed above are on records 001, 007, 015, 030, 031 and 034.
