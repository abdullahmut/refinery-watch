# Architecture

## Purpose

refinery-watch keeps a point-in-time history of refinery outages and a satellite flare signal for
a refined products desk. It reads public news feeds, EIA weekly data and NASA FIRMS, extracts
outage events with an LLM and sends a sourced morning note. It is built to run unattended.

No regulator data is ingested yet. The `tceq_event` table exists and nothing writes to it.

Nothing is deployed, and Terraform has not been applied.

## Status

Built:

- Postgres schema and migrations, with the append-only outage store and `outage_as_of`.
- Seed loaders for sources and refineries.
- Source adapters: Hydrocarbon Processing RSS, GDELT DOC, EIA weekly utilisation. As seeded, the
  HP, EIA and FIRMS jobs are cleared to run. GDELT and Overpass stay off until their robots status
  is checked by hand and set to a clear allow.
- The keyword pre-filter and refinery name matching.
- LLM extraction with the spend cap, and the morning note and its email (record 058).
- The flare signal: the live FIRMS fetch of VIIRS NRT from NOAA-20 and NOAA-21, circle footprints
  from the locations file while Overpass is off, the score in SQL, and one flare line in the note
  for the latest complete UTC day. Tested on synthetic data and hand-made fixtures. Flare alert
  sending through Resend is code only, in no crontab, and has never been run.
- The flare event study, run on the laptop with no database
  ([059](decisions/059-flare-event-study-scores-offline.md)). The run is pending.
- Terraform and cloud-init for three Droplets, with ingest at 1 GB. Compose for the data Droplet.
- Host cron, one file per Droplet in `infra/cron/`: ingest runs the fetches, app runs extraction
  and the note, data runs the nightly backup (records 030 and 031). Each job runs through
  `infra/ops/job.sh` with a lock, a time limit and a Healthchecks ping
  ([060](decisions/060-healthchecks-for-job-pings.md)).
- The nightly encrypted backup and the restore script (record 033).
- The release workflow, which builds the job image on a version tag and pushes it to GHCR, and
  `scripts/deploy.sh`, run on each Droplet, which pulls it by digest and writes the ref the jobs
  run.

Specified, not built:

- The full note: tables by region and unit type, revision lines, the 30-day outlook, job health
  and spend lines.
- The dashboard and its read API, and the Compose stacks for app and ingest.
- Flare alerts on a schedule.
- Error capture with Sentry.

## Droplets

DigitalOcean, London region, one VPC. Cloud firewalls allow SSH on a non-default port from listed
addresses and 443 on app only. On data, port 5432 is open only to the app and ingest Droplet
tags. Nothing else is open on data.

| Droplet | RAM | Role | Runs |
| --- | --- | --- | --- |
| ingest | 1 GB | fetch | source fetch jobs and the flare fetch |
| data | 1 GB | store | Postgres |
| app | 1 GB | serve | dashboard and read API behind Caddy; flare alerts; the only Droplet exposing 443 |

Only the data Droplet runs a Compose stack today. The app and ingest stacks are specified, not
written.

## Database roles

Two roles, split so the app cannot change the schema.

- `refinery_app` is used by every job and the API. It has SELECT and INSERT on the append-only
  tables and no UPDATE or DELETE. Jobs read `PG_HOST`, `PG_APP_USER` and `PG_APP_PASSWORD`, or
  `APP_DATABASE_URL`.
- `refinery_owner` runs migrations and seeds. Its password is in the data Droplet's `.env`, for
  Postgres init only. It is never in the ingest or app `.env`. The operator supplies it in the
  shell when running migrate or seed.

See [014](decisions/014-migrations-and-test-database.md) and the "How each job connects" entry in
[the runbook](runbook.md).

## Storage

Postgres 16 is the only database. It runs in Compose on the data Droplet, bound to the VPC
address.

Raw documents and backups go to Cloudflare R2, over the S3 API
([029](decisions/029-cloudflare-r2-object-store.md)). R2 replaces the MinIO plan in
[008](decisions/008-postgres-and-minio.md). The code writes to any S3 endpoint. R2 is the chosen
store, and nothing has been written to it yet. Two buckets:

- raw, at `raw/{source}/{yyyy}/{mm}/{dd}/{sha}.{ext}`, where `ext` is `html` for article pages
  and `json` for API responses. Ingest writes. App reads.
- backup, for the nightly dump. Only the data Droplet holds its key. `infra/ops/backup.sh` writes to it at 03:30 UTC.

No object store container runs on any Droplet.

## Memory

| Where | Container | Limit |
| --- | --- | --- |
| data | postgres | 384 MB |
| ingest | one job at a time: the fetches and the flare fetch | 192 MB, set by `infra/ops/in-image.sh` |
| app | extraction, the note | 256 MB each, set by `infra/ops/in-image.sh` |
| app | flare alert job | 128 MB, specified; the job is not scheduled |

Postgres is tuned to fit its limit: `shared_buffers` 96 MB, `max_connections` 20, no parallel
workers. About 640 MB of the data Droplet is left for the OS and Docker. Each cron job's limit is
set in its crontab line. Limits for long-running services on app and ingest are set when those
stacks are written.

## Data flow

Steps 1 to 9 are built. Step 10 is specified.

1. Fetch from public news feeds; regulator feeds are not built. Respect robots.txt and rate limits, send a plain
   User-Agent with a contact email, back off on 429 and 5xx, never evade a block. A source row with
   a robots status that is not a clear allow is refused.
2. Hash normalised text with SHA-256. Never process the same hash twice.
3. Write the raw document to an S3 endpoint and a `raw_document` row to Postgres. R2 is the
   chosen store. Nothing has been written to it yet.
4. Pre-filter with keywords before any model call.
5. Check the daily spend cap.
6. Extract with Claude Haiku. Log tokens and cost on every call.
7. Validate. Failures go to review and never reach `outage_event`.
8. Write to `outage_event`.
9. At 06:00 Asia/Dubai, build the note. Every number comes from SQL. Claude Sonnet writes the
   two-sentence summary and nothing else. Email it.
10. The dashboard reads through the API, never the database.

## Flare signal

A separate append-only store, so a satellite signal never sits next to capacity
([036](decisions/036-flare-signal-store.md)). Tables from migration r0009:

| Table | Holds |
| --- | --- |
| `plant_footprint` | outline per plant: OSM polygon, OSM bounds, or a flagged point and radius |
| `flare_detection` | VIIRS detections inside a footprint, per satellite (SNPP, NOAA-20, NOAA-21) and product |
| `flare_coverage` | which plant, day, satellite and product were fetched |
| `flare_day` | daily count, radiative power sum, baseline and z score, with `known_at` and `available_at` |
| `flare_threshold` | the signal and alert thresholds, each with its `known_at` |
| `flare_alert` | the built alert email, one per plant per Dubai day |
| `flare_alert_attempt` | each send attempt, up to 3 |

The app role has SELECT and INSERT only on these. Nothing here writes to `outage_event` or
`event_source`. A flare lifts a `low` confidence to `medium` at query time and no further
([040](decisions/040-flare-confidence-rule.md)). Source and score: records
[037](decisions/037-plant-footprints.md) to [041](decisions/041-flare-alerts-and-shared-mail.md).
Method and limits: [flare-lead-time.md](research/flare-lead-time.md).

## Rules that hold everywhere

- `outage_event` is append-only. UPDATE and DELETE on it are revoked at the database level. A
  revision is a new row with `supersedes` pointing at the row it replaces. The old row is never
  marked. Current rows are those no later row supersedes. An as-of query must see only what was
  known at time T.
- Hard daily spend cap of 1.50 USD, enforced in code.
- Every number in the morning note comes from SQL. The model writes prose only.
- Store UTC. Display Asia/Dubai in the note and say so in the footer. 06:00 Asia/Dubai is 02:00 UTC
  all year, because Dubai has no daylight saving.
- Flaring and regulator records are signals. They are never capacity.
- [docs/definitions.md](definitions.md) is the single source for event types, capacity, dates and
  confidence.

## Undecided

- Whether the spend cap day runs on UTC or Asia/Dubai.
- What the 06:00 note does if the cap is already spent.
- Whether the deploy also checks tag signatures and runs a health check. A draft record exists
  off this lineage and is not settled here.
- Memory limits for long-running services on app and ingest, once those stacks are written.
- The open decisions listed in [docs/definitions.md](definitions.md).
