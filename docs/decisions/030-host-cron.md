# 030: Jobs run from host cron

Date: 2026-11-11

## Context

Every job in the system is a short batch run: fetch a source, extract new documents, send the
morning note, dump the database. They must run on time with nobody watching, on boxes with 512 MB
and 1 GB of memory. The open question was whether the scheduler runs on the host or in a container.

## Options

- Host cron, in `/etc/cron.d`, starting each job as a short-lived container with
  `docker compose run --rm`. Cron is already installed and running on Ubuntu. The cost is that the
  crontab has to be installed on the host, and host time must stay UTC.
- A cron container per box, such as supercronic. The schedule ships inside an image. The cost is
  one more long-running container and one more image to pin and patch, and it needs the Docker
  socket to start job containers.
- systemd timers. Better jitter control and logs in the journal. The cost is two unit files per
  job and a schedule format fewer people read.

## Decision

Host cron. One file per role in `infra/cron/`, installed as `/etc/cron.d/refinery-watch` by the
deploy script. Times are UTC, and the deploy refuses a box whose timezone is not UTC. Each line
calls `infra/ops/job.sh`, which takes a `flock` lock, runs the job container from the deployed
image digest and appends its output to `/var/log/refinery-watch/<job>.log`. logrotate keeps 14
days. The backup on the data box is a host script called from cron in the same way.

## Consequences

Nothing new runs between jobs, so idle memory stays where it is. The schedule is a plain file in
the repo and is tested offline for clashes. A job container that is still running at the next
slot waits on the lock rather than running twice. If host time drifts from UTC every job moves,
which is why the deploy checks it. To undo, put the same lines in a supercronic container. The job
command does not change.

## Amendment, 2026-12-01

The ingest Droplet moved from 512 MB to 1 GB (record 056). All three boxes now have 1 GB. The deployed
image ref that job containers run is the one line in `/etc/refinery-watch/image`, written by
`scripts/deploy.sh`. The crontab is installed by `infra/ops/install-cron.sh <role>`, not by the
deploy script. Both `install-cron.sh` and `scripts/deploy.sh` refuse a box whose clock is not UTC. Job containers run
with `docker run` through `infra/ops/in-image.sh`, not `docker compose run`.
