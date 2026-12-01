# 032: Sentry for errors and job check-ins

Date: 2026-11-11

## Context

The system runs unattended. The operator needs to hear about two things: a job that failed, and a
job that did not run at all. A box that is down sends nothing, so the second needs a watcher
outside the boxes. The boxes have no memory to spare for a monitoring service.

## Options

- Uptime Kuma on one of the Droplets. About 100 MB or more of memory, and it goes down with the
  boxes it is meant to watch.
- Sentry for errors, plus healthchecks.io for heartbeats. Both are hosted, so a dead box is
  noticed. The cost is two accounts and two sets of alert settings.
- Sentry for both: error capture, plus a cron monitor per job that expects a check-in on the job's
  schedule.

## Decision

Sentry for both. `sentry-sdk` is set up once, in the job wrapper that every cron line runs. Each
run sends an `in_progress` check-in, then `ok` or `error`, with the job's schedule taken from the
repo. Sentry opens an issue when a check-in fails, runs too long or does not arrive, and emails the
operator. The backup script on the data box sends the same check-ins over Sentry's HTTP endpoint
with curl.

What is sent: the exception type, a stack trace without local variables, a scrubbed exception
message cut to 300 characters, the job name, the release tag and the box role. No PII, no request
bodies, no breadcrumbs, no article text, no secret values.

## Consequences

One hosted account covers errors and missed runs, and the schedule lives in one place. If Sentry or
its email is down, alerts stop. The morning note footer, which shows the last run of every job,
and the note arriving at all, are the second check. Paid plans may charge per monitor. To switch
heartbeats to healthchecks.io, replace the two check-in functions. Nothing else changes.

## Amendment, 2026-12-01

Record 060 replaces the check-in part of this record. Each job pings a Healthchecks URL from
`infra/ops/job.sh`, read from the `HC_URL_*` key its cron line names (the fetches share one) and
skipped when that key is unset. Sentry error
capture, as described above, is not built yet and still applies when it is.
