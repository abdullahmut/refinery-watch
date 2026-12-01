# 060: Healthchecks pings for scheduled jobs

Date: 2026-12-01

Replaces the check-in part of [032](032-sentry-errors-and-check-ins.md). Sentry for errors is
unchanged. Record 032 is a local record that is not yet in the repository; this record stands on
its own until it is.

## Context

Record 032 chose Sentry cron monitors for missed and failed runs, sent from the job wrapper
through `sentry-sdk`. The wrapper is a bash script on the host, and the data box runs no project
code or Python packages. The jobs still need a watcher outside the boxes that notices a run that
failed and a run that never happened.

## Options

- Sentry check-ins, as in 032. Needs the SDK, or hand-built HTTP calls with the DSN, and the
  monitor schedule kept in step with the crontab.
- Healthchecks (healthchecks.io). One ping URL per check. The wrapper calls it with curl. The
  schedule and grace time are set on the check.
- Nothing hosted. The note footer shows the last run of every job. That only helps once a day, and
  not at all if the app box is down.

## Decision

Healthchecks. `infra/ops/job.sh` pings `HC_URL_<KEY>/start` once it holds the lock, the bare URL
on success, and `/fail` with `job=<name> exit=<code>` in the body on failure or when the lock stays
busy. Each job group has one key, set only on the box that runs it: `HC_URL_FETCH` and
`HC_URL_FLARE` on ingest, `HC_URL_EXTRACT` and `HC_URL_NOTE` on app, `HC_URL_BACKUP` on data. An
unset key means no ping and one line in the job log. The URL holds the check's token, so it reaches
curl on stdin, is never printed, and is removed from the environment before the job runs. A failed
ping never fails the job.

The reason is fewer moving parts: one env value per job and curl, which every box has. No SDK, no
DSN on the data box, and no monitor schedule to keep in step with the crontab from code.

## Consequences

The schedule of each check is typed into Healthchecks by hand and must match `infra/cron/`. The
four fetches share one check, so a single source that stops running is not noticed while the
others still ping. Splitting it later means new `HC_URL_FETCH_<SOURCE>` keys and a `--hc` change in
`ingest.cron`. Sentry error capture from 032 still applies when it is built. To undo, point
`ping()` in `job.sh` at another service.
