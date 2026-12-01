# Runbook

The operator runs every command here by hand. Each entry gives the symptom, the likely cause, the
commands and how to verify.

## Index

- [Run it locally](#run-it-locally): one live run on the laptop, from an empty database to a
  sent note.
- [Reset the laptop database](#reset-the-laptop-database): clean local start.
- [Provision a fresh stack](#provision-a-fresh-stack): no Droplets, or a rebuild.
- [SSH unreachable after first boot](#ssh-unreachable-after-first-boot): timeout or refusal.
- [Start Postgres on the data Droplet](#start-postgres-on-the-data-droplet): new data Droplet.
- [Postgres down after a reboot](#postgres-down-after-a-reboot): container exited.
- [How each job connects to Postgres](#how-each-job-connects-to-postgres): which role, which
  variables, where the owner password lives.
- [Rotate a database password](#rotate-a-database-password): leaked or due.
- [Create the R2 buckets and tokens](#create-the-r2-buckets-and-tokens): first object store setup.
- [Flare signal](#flare-signal): first setup, and when a flare job fails.
- [Scheduled jobs and pings](#scheduled-jobs-and-pings): the crontabs, the wrapper, Healthchecks.
- [Backups and restores](#backups-and-restores): the nightly dump, the monthly restore test, a
  rebuild.
- [Deploy](#deploy): ship a release image to the Droplets, or roll it back.
- [Change a Droplet in Terraform](#change-a-droplet-in-terraform): what reaches a running box,
  and the ingest resize to 1 GB.

A new stack, in order: provision, start Postgres, create the R2 buckets, deploy the first release
(it writes the image file the jobs run), install each crontab, load the flare footprints and
history, then run one backup by hand.

## Run it locally

Symptom: you want one real run on the laptop, from an empty database to a sent note.

Likely cause: first setup, or a check after a change.

The run makes paid model calls, under the daily cap, and sends a real email to
`NOTE_RECIPIENTS`. It needs Docker, uv, GNU Make and bash; on Windows use Git Bash.

Copy `.env.example` to `.env` at the repo root and fill in every key the script requires:
`POSTGRES_PASSWORD`, `PG_HOST`, `PG_OWNER_PASSWORD`, `PG_APP_PASSWORD`, `CONTACT_EMAIL`,
`EIA_API_KEY`, `REFINERIES_CSV_PATH`, `OBJECT_STORE_ENDPOINT`, `OBJECT_STORE_REGION`,
`OBJECT_STORE_BUCKET_RAW`, `OBJECT_STORE_ACCESS_KEY`, `OBJECT_STORE_SECRET_KEY`,
`ANTHROPIC_API_KEY`, `RESEND_API_KEY`, `NOTE_RECIPIENTS` and `NOTE_FROM`. `PG_HOST` must be
`127.0.0.1` or `localhost`. `APP_DATABASE_URL` and `OWNER_DATABASE_URL` must be unset.
`REFINERIES_CSV_PATH` must name a file. The object store keys are a read-write token for the raw
bucket, because the fetches write raw documents.

Check the file first. This reads `.env`, or the file in `ENV_FILE`, and prints no value:

```
bash scripts/live-run.sh --check
```

It warns about every key whose unquoted value holds ` #`, since everything after it is read as a
comment. Quote such values or put comments on their own line. Keys such as `PATH`, `HOME` and
`PYTHON*` in the file are ignored and named.

Then the run. It reads `.env` at the repo root only, as `make up` does:

```
bash scripts/live-run.sh
```

Port 5432 must be free. The script stops if any container other than the local stack publishes
it, and names the container. The steps, in order: `make up`, migrate, seed sources and
refineries, fetch `hp_news`, `hp_refining` and `eia_wpsr`, the flare step, extract, then build and
send the note. Each step prints its name and the UTC time. The script stops at the first failing
step and says `FAILED at step '<name>'`.

The flare step is optional. It runs only when `FIRMS_MAP_KEY` is set and
`REFINERY_LOCATIONS_CSV_PATH` names a file; otherwise it prints `skip:` and the run goes on. It
runs `python -m refinery_watch.flare footprints --circles`, then `python -m refinery_watch.flare
fetch`. A failure in either prints `WARN` and the run goes on to the note. See
[Flare signal](#flare-signal) for the locations file.

Verify: the run ends with `live-run: done.` and one more line, and the note step says `sent`,
`already_sent` or `already_running`. Exit 75 from the note means another note run held the lock;
this run sent nothing, and the script does not count it as a failure. Run again the same day and
each fetch inside its interval logs `status=skipped`, and the note says `already_sent`.

## Reset the laptop database

Symptom: the laptop database needs a clean start, or the test roles are missing because the volume
was created before `20-test-roles.sql` existed. Init scripts run only on an empty volume.

Likely cause: the volume `refinery-watch-local_pgdata` already holds an older cluster. The laptop
stack runs as project `refinery-watch-local`, so it never shares a volume with the Droplet stack.

Laptop only. Never on the Droplet: this deletes all data.

```
make down
docker volume rm refinery-watch-local_pgdata
make up
```

An older laptop volume named `refinery-watch-data_pgdata` is no longer used. Remove it with
`docker volume rm refinery-watch-data_pgdata` if it exists.

Verify, over the container's own socket:

```
docker compose -p refinery-watch-local --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.local.yaml exec -T -e PGPASSWORD=refinery_test_owner postgres psql -U refinery_test_owner -d refinery_watch_test -c 'select 1'
```

The output shows one row with `1`.

## Provision a fresh stack

Symptom: no Droplets exist, or the stack was destroyed and must be rebuilt.

Likely cause: first setup, or a deliberate destroy and apply.

Create the API token in the DigitalOcean control panel as a custom-scope token with an expiry of 30
to 90 days. Grant these scopes: `droplet:create/read/update/delete`,
`vpc:create/read/update/delete`, `firewall:create/read/update/delete`,
`ssh_key:create/read/update/delete`, `tag:create/read/delete`, `image:read`, `regions:read`,
`sizes:read` and `actions:read`. Check the list against the token screen. Grant nothing else, and
do not use a full-access token.

Create `infra/terraform/terraform.tfvars` with these keys. The file is ignored by git and refused
by the pre-commit hook. Never put the API token in it. Until `example.tfvars` exists, use this
template:

```
ssh_public_key       = "ssh-ed25519 AAAAREPLACEWITHYOURPUBLICKEY operator@laptop"
ssh_source_addresses = ["203.0.113.10/32"]
repo_url             = "https://github.com/OWNER/refinery-watch.git"
repo_ref             = "main"
```

The template uses `main` because no tag exists yet. Set `repo_ref` to a release tag before any
deploy. A branch name moves under you. Checking tag
signatures is the deploy spec's job, not this runbook's. Use `0.0.0.0/0` in
`ssh_source_addresses` only with `allow_ssh_from_anywhere = true`.

Never put a secret in cloud-init or in `user_data`. Any process on the box can read it from the
metadata service.

Then, from the repo root:

```
read -rs DIGITALOCEAN_TOKEN && export DIGITALOCEAN_TOKEN
cd infra/terraform
terraform init -lockfile=readonly
terraform plan
terraform apply
terraform output
```

The plan must show a VPC, an SSH key, four tags, four firewalls and three Droplets, and nothing
else. After apply, copy `terraform.tfstate` to one encrypted place off the laptop and outside this
repo (record 006).

Check straight away that port 22 is closed. The command must time out:

```
nc -vz -w 5 <public ip> 22
```

Wait for cloud-init. The sshd move runs after the package installs, so SSH may not answer for
several minutes. Poll the port until it answers:

```
nc -vz -w 5 <public ip> <ssh_port>
```

The first connection trusts the host key on first use. To check it, open the Recovery Console
and compare `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` with the fingerprint ssh prints.
Opening the console resets the root password and power-cycles the box. The steps are under "SSH
unreachable after first boot".

Then on each Droplet:

```
ssh -p <ssh_port> deploy@<public ip>
cloud-init status --wait
sudo sshd -T | grep -Ei '^(port|passwordauthentication|permitrootlogin)'
sudo fail2ban-client status sshd
systemctl is-active docker apt-daily-upgrade.timer
docker compose version
git -C /opt/refinery-watch log -1
free -m
```

Verify:

- `cloud-init status` says `done`.
- `sshd -T` shows `port <ssh_port>`, `passwordauthentication no`, `permitrootlogin no`.
- `fail2ban-client status sshd` lists the jail.
- Both units print `active`.
- The checkout is at `repo_ref`.
- On ingest, a 1 GB box, `free -m` shows at least 500 MB available. Recorded value: none yet.
- `ssh -p <ssh_port> root@<public ip>` is refused.
- `ssh -o PubkeyAuthentication=no -p <ssh_port> deploy@<public ip>` is refused.
- `nc -vz -w 5 <data public ip> 5432` times out.

### Weekly reboot

Unattended upgrades install kernel fixes but never reboot. Once a week, on each Droplet:

```
ls /var/run/reboot-required
```

If the file exists, reboot outside 01:00 to 04:30 UTC, which holds the note and the backup. Do
ingest and app first and data last, and wait for each to answer on SSH before the next:

```
sudo reboot
```

Verify with `uptime` after login.

## SSH unreachable after first boot

Symptom: `ssh -p <ssh_port> deploy@<public ip>` times out or is refused after apply.

Likely cause, in order:

1. The laptop's address is not in `ssh_source_addresses`. The cloud firewall drops it.
2. cloud-init has not finished, or failed before it moved sshd to `ssh_port`. Port 22 is never
   open, so the box has no reachable SSH.
3. sshd stayed on port 22 because the socket unit did not pick up the new port.

Check cause 1 first. Find the current IPv4 address, then compare it with the list:

```
curl -4 -s https://ifconfig.me
grep ssh_source_addresses infra/terraform/terraform.tfvars
```

If the address is missing, add it to `terraform.tfvars` and run `terraform apply`. Firewall rules
change in place and no Droplet is touched.

For causes 2 and 3, use the DigitalOcean control panel. Root has no password, so there are
two ways in.

With a password reset: open the Droplet, choose Access, then Reset root password, then Launch
Recovery Console. The reset power-cycles the box. If the data Droplet is involved, stop the Compose
stack on it first if you can, so Postgres shuts down cleanly. Log in as root with the emailed
password, then run the repair below. When done, lock the account again and delete the email:

```
passwd -l root
passwd -S root
```

`passwd -S root` must show `L` as the second field.

Without a password: power the Droplet off, boot it from the Recovery ISO in the control panel,
mount the root disk, fix the drop-in in `/etc/ssh/sshd_config.d/10-refinery-watch.conf`, and boot
from disk again.

Repair, as root:

```
cloud-init status --long
journalctl -u cloud-init --no-pager | tail -n 80
sshd -t
systemctl is-enabled ssh.socket
ss -ltnp | grep sshd
```

To move sshd by hand, if `sshd -t` is clean:

```
systemctl daemon-reload
systemctl restart ssh.socket
```

If `ssh.socket` is not enabled, run `systemctl restart ssh.service` instead.

If a package step failed, fix the cause shown by `journalctl` and run the failed step by hand.
Do not run `cloud-init clean`. It re-runs `runcmd` on the next boot, and the clone fails because
`/opt/refinery-watch` already exists. To rebuild from scratch, replace the Droplet instead, as in
[Change a Droplet in Terraform](#change-a-droplet-in-terraform), on a box that holds no data.

Verify: from the laptop, `ssh -p <ssh_port> deploy@<public ip>` logs in, and
`nc -vz -w 5 <public ip> 22` times out.

## Start Postgres on the data Droplet

Symptom: the data Droplet is new, or Postgres is not running and nothing has started it.

Likely cause: first setup. Nothing starts the stack by itself the first time.

Put `.env` in `/opt/refinery-watch`, owned by `deploy`, mode `0600`. Set `POSTGRES_PASSWORD`,
`PG_OWNER_PASSWORD` and `PG_APP_PASSWORD` to fresh values from `openssl rand -hex 24`. Set
`DATA_BIND_ADDR` to `private_ipv4["data"]` from `terraform output private_ipv4`. It must start
with the VPC prefix `10.110.0.`. Any other value is a mistake: Postgres only accepts clients from
`10.110.0.0/24`. Then, on the Droplet:

```
cd /opt/refinery-watch
stat -c '%U %a' .env
docker compose --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.vpc.yaml up -d --wait
```

`stat` must print `deploy 600`. If `DATA_BIND_ADDR` is empty, Compose stops and says to set it.

Verify:

```
docker compose --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.vpc.yaml ps
ss -ltn | grep 5432
docker stats --no-stream
free -m
```

- `ps` shows `postgres` as `healthy`. The check needs the `refinery_app` role, so `unhealthy` after
  a first start means the init script failed. Read `docker compose ... logs postgres`, then see
  the reset rule below.
- `ss` shows 5432 on the private address only, never `0.0.0.0` or `*`.
- `docker stats` shows memory under the 384 MiB limit.
- Write down the `available` column of `free -m`. It must be at least 500 MB.

Recorded value: none yet.

If the first init failed, the data volume now holds a cluster without roles and the script will
not run again. On a Droplet with no data yet, first check that the database is empty. This must
print `0`:

```
docker compose --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.vpc.yaml exec -T -u postgres postgres psql -d postgres -tAc "select count(*) from pg_database where datname='refinery_watch'"
```

If it prints anything else, stop. Then run `docker compose ... down`, then
`docker volume rm refinery-watch-data_pgdata`, fix the cause and run `up` again. Never do this
once the database holds data.

## Postgres down after a reboot

Symptom: after a reboot, `docker ps` does not list `postgres`, or `ps` shows it exited.

Likely cause: Docker started before the private address was up, so the port bind failed. The
restart policy does not retry a failed bind.

Fix, on the Droplet:

```
cd /opt/refinery-watch
docker compose --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.vpc.yaml up -d --wait
```

Verify as in the entry above: `postgres` is `healthy` and `ss -ltn | grep 5432` shows the private
address. If `up` still fails on the bind, check `ip -4 addr show eth1` for the private address and
compare it with `DATA_BIND_ADDR`.

## How each job connects to Postgres

Ingest and app jobs connect as `refinery_app`. They read `PG_HOST`, `PG_PORT` (default 5432),
`PG_DATABASE` (default `refinery_watch`), `PG_APP_USER` (default `refinery_app`) and
`PG_APP_PASSWORD`. The optional `APP_DATABASE_URL` replaces all of them. Set one way or the
other, never both: the job refuses to start if both are set.

Migrations and seeds connect as `refinery_owner`. The operator supplies `PG_OWNER_PASSWORD`
(with `PG_OWNER_USER` if the role name differs), or `OWNER_DATABASE_URL`, in the shell at run
time only:

```
read -rs PG_OWNER_PASSWORD && export PG_OWNER_PASSWORD
python -m refinery_watch.db.migrate
unset PG_OWNER_PASSWORD
```

On the Droplets, the owner password is stored only in the data Droplet's `.env`. Compose passes it
to the postgres container, which keeps it in its environment, and the init script uses it once to
create the role. It is never in the ingest or app `.env`, and no job reads it from a file. The same
both-set rule applies.

Each role reads only its own override. Plain `DATABASE_URL` is not read by anything. Errors name
the missing variable and never print a password or a connection string.

Verify: with only `APP_DATABASE_URL` set, `python -m refinery_watch.db.migrate` exits 2 and names
`PG_HOST`.

## Rotate a database password

Symptom: a password leaked or must change. The init script does not run again, so editing `.env`
alone changes nothing inside Postgres.

Likely cause: roles are created once, on an empty data volume.

Edit `.env` first. Then load it in a subshell, so the passwords are gone from your shell when it
ends, and set the new password inside Postgres. The
value travels in the environment and on stdin. It is never in a command line, and the session does
not log failed statements. Example for the app role, on the Droplet:

```
cd /opt/refinery-watch
(
set -a; . ./.env; set +a
docker compose --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.vpc.yaml exec -T -e PG_APP_PASSWORD -u postgres postgres psql -v ON_ERROR_STOP=1 -d postgres <<'SQL'
SET log_min_error_statement TO panic;
\set VERBOSITY terse
\getenv pw PG_APP_PASSWORD
ALTER ROLE refinery_app PASSWORD :'pw';
SQL
)
```

For the owner role, use `refinery_owner` and `PG_OWNER_PASSWORD` in both places. Then run the `up
-d` command from the start entry again, so the container environment matches `.env`. Restart every
service that connects as that role, so it reads the new value.

Verify. Type the new password at the prompt. Nothing is echoed or stored in history:

```
read -rs PGPASSWORD && export PGPASSWORD
docker compose --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.vpc.yaml exec -T -e PGPASSWORD postgres psql -U refinery_app -d refinery_watch -c 'select 1'
unset PGPASSWORD
```

The output shows one row. Then run the same three lines again and type the old password. The
output must say `password authentication failed for user "refinery_app"`.

## Create the R2 buckets and tokens

Symptom: raw documents or backups fail to upload, or the object store has never been set up.

Likely cause: first setup, a deleted bucket, or an expired token.

In the Cloudflare dashboard, open R2 and create two buckets: `refinery-watch-raw` and
`refinery-watch-backup`. Keep both private. Do not enable public access.

Create three R2 API tokens under R2, Manage API tokens. Do not choose Admin or an account-wide
scope.

- Ingest raw token: Object Read & Write on `refinery-watch-raw` only. It lives on the ingest
  Droplet.
- App raw token: Object Read on `refinery-watch-raw` only. It lives on the app Droplet. It uses the
  same `OBJECT_STORE_ACCESS_KEY` and `OBJECT_STORE_SECRET_KEY` names, with its own value.
- Backup token: Object Read & Write on `refinery-watch-backup` only. It lives on the data Droplet
  only, in `OBJECT_STORE_BACKUP_ACCESS_KEY` and `OBJECT_STORE_BACKUP_SECRET_KEY`. R2 has no object
  lock, so write access is also delete access. A break-in on the data Droplet can erase the
  backups. Keeping the token off ingest and app means a break-in there cannot.

Add a lifecycle rule on `refinery-watch-backup` under Settings, Object lifecycle rules. Delete
objects under `daily/` after 14 days. Delete objects under `monthly/` after 400 days, about 13
months. This matches record 033.

The backup token can delete what it wrote. Check whether R2 offers bucket locks or retention rules
on your account. If it does, add one on `refinery-watch-backup` that keeps `daily/` for 14 days and
`monthly/` for 400 days, the same as the lifecycle rules, so a break-in on the data Droplet cannot
erase the backups. This is a step for the operator in the dashboard; nothing in the repo sets it.

Set a 90-day TTL on all three. An expired backup token stops backups silently unless the backup
heartbeat alerts, so rotate before expiry. Copy each access key ID and secret once, straight into
`.env`. The secret is not shown again.

On each Droplet, add only the values for the token it holds. The laptop `.env` holds no backup key.
It needs no object store values at all unless you read raw documents locally. In that case give it
the app read-only raw token and nothing else. `OBJECT_STORE_BACKUP_*` exists only in the data
Droplet's `.env`. Write the values in an editor, never with `echo` or `export` on a command line:

```
OBJECT_STORE_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
OBJECT_STORE_REGION=auto
OBJECT_STORE_BUCKET_RAW=refinery-watch-raw
OBJECT_STORE_ACCESS_KEY=<raw token access key id>
OBJECT_STORE_SECRET_KEY=<raw token secret>
OBJECT_STORE_BUCKET_BACKUP=refinery-watch-backup
OBJECT_STORE_BACKUP_ACCESS_KEY=<backup token access key id>
OBJECT_STORE_BACKUP_SECRET_KEY=<backup token secret>
```

Verify on each Droplet with the token it holds. Ingest runs a put and a get with the raw read-write
token. App runs the get only with its read-only token, after the ingest put, and does not delete the
object. The data Droplet runs a put and a get with the backup token. The shell expands the keys into
a here-document that curl reads from stdin, so neither key appears in a command line or in the
process list. Run it in a subshell so the values are gone afterwards.

Ingest:

```
(
set -a; . ./.env; set +a
f=$(mktemp)
printf 'runbook check' > "$f"
curl -sS -f -K - -X PUT -T "$f" "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_RAW/runbook/check.txt" <<CFG
user = "$OBJECT_STORE_ACCESS_KEY:$OBJECT_STORE_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
curl -sS -f -K - "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_RAW/runbook/check.txt" <<CFG
user = "$OBJECT_STORE_ACCESS_KEY:$OBJECT_STORE_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
rm -f "$f"
)
```

App, get only:

```
(
set -a; . ./.env; set +a
curl -sS -f -K - "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_RAW/runbook/check.txt" <<CFG
user = "$OBJECT_STORE_ACCESS_KEY:$OBJECT_STORE_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
)
```

Data Droplet, backup token:

```
(
set -a; . ./.env; set +a
f=$(mktemp)
printf 'runbook check' > "$f"
curl -sS -f -K - -X PUT -T "$f" "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_BACKUP/runbook/check.txt" <<CFG
user = "$OBJECT_STORE_BACKUP_ACCESS_KEY:$OBJECT_STORE_BACKUP_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
curl -sS -f -K - "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_BACKUP/runbook/check.txt" <<CFG
user = "$OBJECT_STORE_BACKUP_ACCESS_KEY:$OBJECT_STORE_BACKUP_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
rm -f "$f"
)
```

A put prints nothing and a get prints `runbook check`. On app, a `403` on a put is expected, because
the token is read-only. On ingest and data, a `403` means the token scope or the keys are wrong. A
`404` on a put means the bucket name in `.env` does not match the bucket. Delete the
`runbook/check.txt` object in each bucket in the dashboard afterwards.

To rotate a token, create a new one with the same scope and TTL, edit `.env`, repeat the check,
then delete the old token in the dashboard. The ingest check covers the ingest raw token. The app
check covers the app read-only token. The data check covers the backup token.

## Flare signal

Symptom: setting up the flare signal for the first time, or one of its jobs is failing.

Likely cause: first setup, a source that robots.txt does not allow, a missing setting, or a plant
with no footprint.

The method, its limits and its status are in `docs/research/flare-lead-time.md`. The signal is a
cross-check. It is not a confirmed outage and not capacity.

The live fetch takes VIIRS near-real-time (NRT) detections from NOAA-20 and NOAA-21, for the
last three UTC days, and scores the plant-days it touched. S-NPP NRT ended on 2 Nov 2026; S-NPP
is used only for days before that, in the backfill. Footprints are circles round each plant's
point in the locations file, written by `footprints --circles`, because the Overpass source is
not cleared. The note shows one flare line, for the latest complete UTC day only: a day that has
ended, whose 3 hours of FIRMS latency have passed, and whose every plant row was scored after
that. It names plants whose z score is at or above the signal threshold with enough detections:
z 3.5 and 1 detection as seeded, until `flare calibrate --kind signal --write` records a new one,
which needs about 1,000 quiet scored plant-days. A plant-day has a z score only after 60 scored
days before it, so on a fresh database the note has no flare line until the backfill has run.

### Settings

The owner adds these to `.env` by hand. Values never go in a committed file.

```
# Flare signal, ingest only. On the laptop, live-run.sh reads the same two keys.
FIRMS_MAP_KEY=
REFINERY_LOCATIONS_CSV_PATH=
# Flare alerts and the note, app only.
NOTE_FROM=
RESEND_API_KEY=
FLARE_ALERT_DAILY_MAX=10
```

`NOTE_RECIPIENTS` is already in the template. `FLARE_ALERT_DAILY_MAX` is a whole number from 1 to
50. The locations file has one row per plant:

```
refinery_id,lat,lon,radius_m,osm_ref,source_url,verified
```

`refinery_id` is the id from `refineries.csv`, in the form `R1234`. `radius_m` is 500 to 10000
and blank means 2500. `osm_ref` is blank or `way/123` or
`relation/456`. `verified` is `yes` or `no`. A bad row stops the command and names the line.

### Before the first run

`nasa_firms` is seeded with robots status `allowed_crawl_delay_1s`: robots.txt allowed `/api/`
with a crawl delay of 1 s when it was checked. `osm_overpass` is seeded `unchecked`, so the
Overpass job refuses to run. Check both robots.txt files by eye again before the first run. If
FIRMS now disallows `/api/`, stop. The fetcher will refuse the path, and we do not work round it.

```
export CONTACT_EMAIL='<your contact address>'
UA="refinery-watch/0.1 (+mailto:$CONTACT_EMAIL)"
for h in overpass-api.de firms.modaps.eosdis.nasa.gov; do echo "=== $h"; curl --fail --location --compressed --max-time 30 -A "$UA" "https://$h/robots.txt" | head -40; sleep 5; done
curl --fail --max-time 30 -A "$UA" "https://overpass-api.de/api/status"
```

The status page should show a free slot. If not, wait.

Request a MAP_KEY in a browser at `https://firms.modaps.eosdis.nasa.gov/api/map_key/`. The key
arrives by email. Put it in the ingest `.env` as `FIRMS_MAP_KEY`. Never paste it into a file in the
repo, a command line that is logged, or a chat.

To turn Overpass on, set the `osm_overpass` status in `data/sources.csv` to the one that matches
what you read, by pull request, and load the sources again. Until then use circles.

Save one real reply of each kind so the parser tests can run on real files. Put them under
`tests/fixtures/sources/overpass/` and `tests/fixtures/sources/firms/`. Check that the key is not in
any saved file:

```
read -rs FIRMS_MAP_KEY
grep -c -F -f <(printf '%s\n' "$FIRMS_MAP_KEY") tests/fixtures/sources/firms/* || true
unset FIRMS_MAP_KEY
```

The count must be 0 for every file. Compare the real column names with the list in
`flare/firms.py`. The parser fails on a reply that lacks them, and says so.

### First load

Run these in order, by hand.

1. Compile `refinery_locations.csv` for the plants in `refineries.csv`. Put it where
   `REFINERY_LOCATIONS_CSV_PATH` points on ingest.
2. Load the source rows with `python -m refinery_watch.db.seed sources`, as the owner role.
3. `python -m refinery_watch.flare footprints --circles`. It writes a circle for each plant in
   the locations file and sends no request. It never replaces an OSM outline already stored.
   Every output names a circle footprint as approximate. Only once `osm_overpass` is cleared, run
   `python -m refinery_watch.flare footprints` instead: it does at most 100 plants a run, new
   plants first, and writes a flagged circle where OSM has no outline. Repeat it until every
   plant has a footprint.
4. `python -m refinery_watch.flare backfill --from <today minus 455 days> --to <yesterday>`.
   Each run takes at most 150 requests and picks up where the last one stopped. Repeat until the
   job note stops saying requests are left. The backfill uses the FIRMS data availability list
   first, so the key must work.
5. `python -m refinery_watch.flare research --out docs/research/flare-lead-time-results.md`. Then
   `calibrate --kind signal` and `calibrate --kind alert`. Read the curves. Add `--write` only if
   you are happy with the chosen value. `calibrate` refuses with exit code 3 when there are fewer
   than 1,000 quiet scored plant-days.
6. `python -m refinery_watch.flare alert` on app. This is a dry run. It prints the subject and body
   of each alert that would go out, and writes and sends nothing. Read the output.
7. `flare fetch` is already in `infra/cron/ingest.cron`, every 3 hours at minute 40 under the
   ingest job lock. Until step 3 has run it exits 1 and logs `no footprints; run the footprints
   command first`, so leave `HC_URL_FLARE` empty until then. `flare alert --send` is not in the
   crontab yet. Add it to `infra/cron/app.cron` by pull request: every 30 minutes, with its own
   lock and a 128 MB limit.

Step 3 reads the locations file. On a Droplet, jobs run in the image, which holds
`data/sources.csv` but mounts no host file, so the locations file is not visible there. No tested
command runs step 3 on a Droplet yet. Settle it before the first load on ingest.

Exit codes: 0 ok, 1 failed, 2 setting or usage, 3 refused. Each job writes a `job_run` row.

### Event study

The event study runs on the laptop, needs no database and writes nothing to one. It reads
`FIRMS_MAP_KEY`, `CONTACT_EMAIL` and the locations file, and takes about 50 minutes. The command,
how it resumes and where the results go are under "Running the study" in
`docs/research/flare-lead-time.md`. The run is pending.

### When it fails

- **The job says the robots status is not a clear allow.** The source row is not cleared, as
  `osm_overpass` is as seeded. Check robots.txt by eye, then change the row in
  `data/sources.csv` and load the sources again. Do not edit the database by hand.
- **`host_blocked` or a 4xx in the note.** The host refused us. The job stops for that host. Do not
  retry in a loop. Wait, and read the host's usage page.
- **`no footprints; run the footprints command first`.** Run step 3 above.
- **A plant never gets a score.** A day needs both satellites fetched and 60 scored days before
  it. Check `flare_coverage` for the plant, then run the backfill again.
- **No alert came.** Run `alert` without `--send` and read the candidates. A plant gets one alert
  per Dubai day, and at most `FLARE_ALERT_DAILY_MAX` go out in total. The log line for a plant
  that was held back says `capped`.
- **The send failed.** The job retries the stored email on each run, up to 3 attempts in 18 hours,
  with the same key. A changed `NOTE_RECIPIENTS` or `NOTE_FROM` refuses the retry. Put the old
  value back, or wait for the 18 hours to pass.
- **The key may have leaked.** The key sits in the request path, so it must never be in a log, a
  note or a stored URL. If it appears anywhere, request a new MAP_KEY and replace the old one.

### Limits

The fetch holds one FIRMS reply at a time, 5 MB at most, inside the 192 MB container limit that
`infra/ops/in-image.sh` sets for each ingest job. Nothing else runs at the same time. The
alert job runs on app with a 128 MB limit. No statistics run in Python on the Droplets.

## Scheduled jobs and pings

Symptom: setting up the schedule on a box, or a Healthchecks alert says a job failed or is late.

Likely cause: first setup, a failing job, a box that is down, or a lock held by a stuck run.

Every job runs from host cron (record 030) at a fixed UTC time. Each Droplet has one file in
`infra/cron/`, installed as `/etc/cron.d/refinery-watch`:

| Job | Droplet | Schedule (UTC) | Lock | Lock wait | Time limit | Ping key |
| --- | --- | --- | --- | --- | --- | --- |
| fetch hp_news | ingest | `5 0,2-23 * * *` | ingest | 54 min | 25 min | `HC_URL_FETCH` |
| fetch hp_refining | ingest | `15 0,2-23 * * *` | ingest | 44 min | 25 min | `HC_URL_FETCH` |
| fetch eia_wpsr | ingest | `35 0,2-23 * * *` | ingest | 24 min | 25 min | `HC_URL_FETCH` |
| flare fetch and score | ingest | `40 0,3,6,9,12,15,18,21 * * *` | ingest | 19 min | 25 min | `HC_URL_FLARE` |
| extract | app | `45 0,2-23 * * *` | extract | 14 min | 40 min | `HC_URL_EXTRACT` |
| note | app | `0 2 * * *`, retries `20 2 * * *` and `0 3 * * *` | note | 10 min | 15 min | `HC_URL_NOTE` |
| backup | data | `30 3 * * *` | backup | 30 min | 30 min | `HC_URL_BACKUP` |

02:00 UTC is 06:00 Asia/Dubai all year, since Dubai has no daylight saving. Times are UTC because
the host clock is UTC: cloud-init sets `Etc/UTC`, and the install script refuses any other zone.
No line uses `CRON_TZ`. A source that is run again inside its own fetch interval logs
`status=skipped` and fetches nothing, so the hourly slots are safe. Each lock wait ends before
minute 59 of the hour, so a 00:xx line never starts in hour 01, which is kept clear for the note.
A run over its time limit gets TERM, then KILL 60 seconds later. The note's limit, 15 minutes
plus 1 to kill, ends before its next retry, and the note treats a `job_run` row older than 17
minutes as stale, so a killed 02:00 run does not block the 02:20 retry.

Each line calls `/opt/refinery-watch/infra/ops/job.sh`. It waits for the job's `flock` lock, loads
`/opt/refinery-watch/.env`, pings Healthchecks, runs the command under its time limit and appends
all output to `/var/log/refinery-watch/<job>.log`. The logs are readable by `deploy` only, and
logrotate keeps 14 days. Container jobs run through `infra/ops/in-image.sh`, which starts the image
named in `/etc/refinery-watch/image` as `refinery-watch-<job>`, with a memory limit of 192 MB on
ingest and 256 MB on app, and stops the container when the time limit is hit. The image file holds
one digest-pinned reference and is written by `scripts/deploy.sh` (see [Deploy](#deploy)).

Exit codes: the job's own, 124 or 137 after the time limit, 2 for a missing env file, 75 when the
lock stayed busy. The note also exits 75 when another note run is still in progress, and sends
nothing.

Rules for `.env` on the boxes, because the job wrapper reads it without running it as shell: one
`KEY=value` per line, no spaces around `=`, and no `$` or `\` in a value. Quotes round a value are
removed. A value holding `$` or `\` is kept as written and the log names the key. Keys that change
how bash, curl, docker or the wrapper behave are dropped and named in the log: `PATH`, `TZ`,
`TMPDIR`, `*_PROXY`, `CURL_*`, `SSL_CERT_*`, `DOCKER_*`, `BASH_*`, `RW_*`, `BACKUP_STAMP` and
similar. A malformed line is reported by line number, never by its text.

Install, as root on the Droplet, after `.env` and the image file are in place. On a new box the
first run of `scripts/deploy.sh` writes the image file (see [Deploy](#deploy)):

```
cd /opt/refinery-watch
sudo infra/ops/install-cron.sh <ingest|app|data>
```

Healthchecks (record 060): create one check per ping key. Use the Cron schedule type, time zone
UTC, and a grace time of 60 minutes, above the longest lock wait of 54 minutes. Paste each ping URL
into the `.env` of the box that runs the job. Write it in an editor, never on a command line. The
URL holds the check's token. The wrapper never prints it and removes it from the environment before
the job starts. An empty key means no ping and one `no ping` line in the job log.

| Check | Box | Cron expression |
| --- | --- | --- |
| `HC_URL_FETCH` | ingest | `5,15,35 0,2-23 * * *` |
| `HC_URL_FLARE` | ingest | `40 */3 * * *` |
| `HC_URL_EXTRACT` | app | `45 0,2-23 * * *` |
| `HC_URL_NOTE` | app | `0 2 * * *` |
| `HC_URL_BACKUP` | data | `30 3 * * *` |

The note's retries at 02:20 and 03:00 also ping. That is fine: a retry after a sent note exits 0.

`gdelt_doc` is not in the ingest crontab. Its source is seeded `unchecked`, so every run would
exit 1 and fail the shared `HC_URL_FETCH` check. It comes back once the source is cleared in
`data/sources.csv`: add its line to `infra/cron/ingest.cron` at minute 25, with `--wait 2040`
and `--timeout 1500` like the other fetches, add 25 to the `HC_URL_FETCH` check's minutes, and
remove `gdelt_doc` from `NOT_SCHEDULED` in `tests/infra/test_cron.py`.

Verify on each box:

```
cat /etc/cron.d/refinery-watch
date +%Z
ls -l /var/log/refinery-watch/
tail -n 20 /var/log/refinery-watch/<job>.log
```

`date` prints `UTC`. After the first scheduled run, each log has a `start:` and an `end: exit=0`
line, and the check in Healthchecks shows a ping.

To run one job now, log in as `deploy` and run the command part of its cron line with `$OPS`
written out. For example, the note on app:

```
/opt/refinery-watch/infra/ops/job.sh --lock note --hc NOTE --wait 600 --timeout 900 note -- /opt/refinery-watch/infra/ops/in-image.sh 256m python -m refinery_watch.note send
```

When an alert comes:

- **Failed.** Read the job's log. The `/fail` ping body says the exit code. Exit 2 is a setting:
  the log names the missing key. Exit 1 is a failed run; for a source whose robots status is not
  cleared the log line says `robots status is not a clear allow`.
- **Exit 124 or 137.** The run hit its time limit. Read the log for the step it was on.
- **Exit 75.** The lock stayed busy for the whole wait, or for the note, another note run was still
  in progress. Find a stuck run with `docker ps` and read its log before stopping it.
- **Note retries.** A retry for the same Dubai date sends the stored note again, unchanged, under
  the key `refinery-watch-note-<date>`. If Resend answers 409 `invalid_idempotent_request`, an
  email already went out under that key, for example from a run whose reply was lost or before
  `NOTE_RECIPIENTS` changed. The log says `detail=idempotent_conflict` and the row is marked sent
  with `send_detail = idempotent_conflict`. Check the inbox; do not send it again by hand.
- **Late, with no ping at all.** The box is down, cron is not running, or the crontab is missing.
  Check `systemctl is-active cron` and the file above.

## Backups and restores

Symptom: setting up the nightly backup, the monthly restore test, or rebuilding the data Droplet.

Likely cause: first setup, a scheduled test, or lost data.

At 03:30 UTC the data box runs `infra/ops/backup.sh` (record 033). It runs `pg_dump -Fc` inside the
Postgres container, reads the row count of every table from the dump into a manifest, encrypts the
dump with age to `BACKUP_AGE_RECIPIENT`, and uploads both files to the backup bucket with curl:

```
daily/refinery_watch-<yyyymmddThhmmssZ>.dump.age
daily/refinery_watch-<yyyymmddThhmmssZ>.manifest.tsv
```

On the first of the month the same two files also go under `monthly/`. The bucket's lifecycle
rules delete `daily/` after 14 days and `monthly/` after 400 days (see "Create the R2 buckets and
tokens"). The manifest holds only table names and counts, so it is not encrypted.

Set up the key once, on the laptop. The private key never goes on a VM:

```
age-keygen -o refinery-watch-backup.key
```

It prints the public key, `age1...`. Put that in the data `.env` as `BACKUP_AGE_RECIPIENT`. Keep the
private key file in two offline places. Losing it loses every backup.

Run a backup now: log in to the data box as `deploy` and run, without sudo:

```
/opt/refinery-watch/infra/ops/job.sh --lock backup --hc BACKUP --wait 1800 --timeout 1800 backup -- /opt/refinery-watch/infra/ops/backup.sh
tail -n 20 /var/log/refinery-watch/backup.log
```

The log ends with `backup: done, <n> tables` and `end: exit=0`.

### Restore safety rule

`infra/ops/restore.sh` never drops or overwrites a database:

- The target must start with `restore_` and must not exist. The script creates it.
- The production name, `PG_DATABASE` or `refinery_watch`, is refused unless `--force-prod` is
  given. Even then the database must exist and hold no tables, as it does on a rebuilt data box
  right after the init script. A database with tables is never written to.

It only restores from a local file, `--file <path>.dump.age`, with the `.manifest.tsv` of the same
name beside it. It never downloads: the backup token is only on the data box and the age private
key is never on a VM, so no one place holds both. Download the two files from the R2 dashboard. The
script reads no `.env`. It takes `PG_CONTAINER`, the Postgres container name, and `PG_DATABASE`
from the shell.

After `pg_restore` the script counts the rows of every table and compares them with the manifest.
Any difference exits 1 and lists the tables. Exit 3 means the safety rule refused.

### Monthly restore test

On the laptop, with the local stack up (`make up`). Download the latest `daily/` dump and its
manifest from the R2 dashboard into one folder outside the repo. Then, from the repo root:

```
export PG_CONTAINER=refinery-watch-local-postgres-1
make restore ARGS="--target restore_<yyyymmdd> --identity <path to refinery-watch-backup.key> --file <folder>/refinery_watch-<stamp>.dump.age"
```

Verify: the output says `restore: restore_<yyyymmdd> matches the manifest`. Then drop the test
database:

```
docker exec -i -u postgres refinery-watch-local-postgres-1 psql -d postgres <<'SQL'
DROP DATABASE restore_<yyyymmdd>;
SQL
```

Delete the downloaded files. Write the date and the table count in this entry. Recorded value:
none yet.

### Rebuild the data Droplet from a backup

Start Postgres on the new box as in "Start Postgres on the data Droplet". The init script creates
an empty `refinery_watch`. Do not run the migrations: the dump holds the schema.

The backup key must not go on the box, so the dump travels under a one-time key. On the laptop,
download the dump and its manifest from the R2 dashboard into a new folder `transfer/`, outside
the repo, then:

```
age-keygen -o transfer.key
mv transfer/refinery_watch-<stamp>.dump.age backup.dump.age
age -d -i <path to refinery-watch-backup.key> backup.dump.age | age -r <public key printed above> -o transfer/refinery_watch-<stamp>.dump.age
rm backup.dump.age
```

Copy `transfer/` and `transfer.key` to `/opt/refinery-watch/` on the box with `scp`. Then on the
box, as `deploy`:

```
cd /opt/refinery-watch
infra/ops/restore.sh --target refinery_watch --force-prod --identity transfer.key --file transfer/refinery_watch-<stamp>.dump.age
rm -rf transfer transfer.key
```

Delete `transfer/` and `transfer.key` on the laptop too.

Verify: the output says `restore: refinery_watch matches the manifest`. Then run a backup by hand
as above and install the crontab.

## Deploy

Symptom: a release is ready to run, or the running release is bad.

Every box runs jobs from one image, named by digest in `/etc/refinery-watch/image` (record 034).
The image has no entry point. A job passes its whole command:
`docker run IMAGE python -m refinery_watch.<module> [args]`.
A deploy restarts nothing, because every job today is a short-lived container started by cron.
The next job run uses the new image. Once the record 056 poll service runs from the image under
Compose, `deploy.sh` must also recreate that service. Record 056 is a local draft, not yet in the
repo.

Do not deploy from 01:00 to 03:00 UTC, when the note runs. Its last retry starts at 03:00, so wait
until 03:20 UTC.

1. Tag a commit that is on main, from the laptop, and push the tag:

   ```
   git tag -s vX.Y.Z <commit>
   git push origin vX.Y.Z
   ```

2. The `release` workflow runs the CI checks, then builds the image and pushes it to
   `ghcr.io/OWNER/refinery-watch` as `vX.Y.Z` and as the commit SHA. Its job summary prints the
   deploy command with the digest. Copy it from there. Never deploy by tag.

   After the first release only: in the package settings on GitHub, set the package to public, so
   the boxes pull without a token. A public image publishes `src/`. That is fine only while the
   repo is public. If the repo is private, keep the package private and log the boxes in to GHCR
   with a token that has only `read:packages`.

3. On the laptop, check that CI built that digest from this repo:

   ```
   gh attestation verify oci://ghcr.io/OWNER/refinery-watch@sha256:<digest> --repo OWNER/refinery-watch
   ```

4. On ingest, then app, check out the tag and run the deploy script:

   ```
   ssh -p <ssh_port> deploy@<public ip>
   cd /opt/refinery-watch
   git fetch --depth 1 origin tag vX.Y.Z
   git checkout --detach vX.Y.Z
   sudo bash scripts/deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<digest>
   ```

   The script refuses any image whose owner differs from the checkout's `origin` remote. It pulls
   the image and stops, changing nothing, unless the image has that digest, is linux/amd64, was
   built from the checked-out commit and starts with no network. If `gh` is installed on the box,
   it also runs `gh attestation verify` and stops if that fails. Without `gh` it prints that the
   attestation was not checked there, which is why step 3 runs on the laptop. It never logs in to
   another host. Data runs no job from the image, only the backup host script, so it needs no
   deploy.

5. `deploy.sh` only writes the image ref. It does not touch the crontab. On a new box, or when
   `infra/cron/` changed in this release, install the schedule from the same checkout, as in
   [Scheduled jobs and pings](#scheduled-jobs-and-pings). Do this on data too, with role `data`:

   ```
   sudo infra/ops/install-cron.sh <ingest|app|data>
   ```

Verify:

```
bash /opt/refinery-watch/scripts/deploy.sh --status
tail -n 3 /etc/refinery-watch/deploy.log
```

`current` is the new ref and `previous` is the one before.

Rollback: check out the previous release tag, then swap back to the previous image:

```
cd /opt/refinery-watch
git fetch --depth 1 origin tag vX.Y.W
git checkout --detach vX.Y.W
sudo bash scripts/deploy.sh --rollback
```

If the script says the image is from another commit, check out the tag for that commit and run it
again. `--rollback` run twice returns to the newer release.

## Change a Droplet in Terraform

Symptom: a Terraform variable or a Droplet size must change on a running stack.

Likely cause: a planned change, such as the ingest resize below.

### What changes reach running Droplets

The Droplet resource ignores `user_data` and `ssh_keys`. Editing `ssh_public_key`, `repo_url`,
`repo_ref` or the cloud-init files changes nothing on a running box and never destroys one. They
reach only new Droplets.

Changing `ssh_port` moves the firewall on running Droplets at once. Change it only together with
`-replace` on every Droplet, or move sshd by hand first. If the firewall moves first, sshd is still
on the old port and every box is unreachable. Recover with the Recovery Console, as in
[SSH unreachable after first boot](#ssh-unreachable-after-first-boot).

Changing a size in `droplet_sizes` resizes the box in place and powers it off. Do it in a quiet
window, and stop the Compose stack on the box first.

Changing `vpc_ip_range` replaces the VPC, so it replaces all three Droplets, including the data
disk. Do not change it once the data box holds data.

To apply a cloud-init change to one box, replace it on purpose:

```
terraform apply -replace='digitalocean_droplet.node["ingest"]'
```

Replacing the data Droplet deletes its disk. Do not do that once it holds data.

If apply fails on the SSH key with a duplicate error, the same key is already uploaded to the
account. Delete the old upload in the control panel, or import it by its numeric ID:

```
doctl compute ssh-key list
terraform import digitalocean_ssh_key.operator <numeric key id>
```

### Move ingest to 1 GB

Record 056 (local draft) moves ingest from `s-1vcpu-512mb-10gb` to `s-1vcpu-1gb`. Do it outside
01:00 to 03:00 UTC. The resize powers the box off, and its disk grows from 10 GB to 25 GB. A grown
disk cannot shrink, so ingest can never go back to the 512 MB size. A fresh stack needs none of
this: its first apply creates ingest at 1 GB. From the repo root:

```
read -rs DIGITALOCEAN_TOKEN && export DIGITALOCEAN_TOKEN
terraform -chdir=infra/terraform init -lockfile=readonly
terraform -chdir=infra/terraform plan -out=ingest-1gb.tfplan
terraform -chdir=infra/terraform apply ingest-1gb.tfplan
```

`plan` reads `infra/terraform/terraform.tfvars` and the local state in `infra/terraform/` (record
006); nothing else needs a flag. `init` only installs the locked provider. The plan must show
`0 to add, 1 to change, 0 to destroy`: one in-place update of `digitalocean_droplet.node["ingest"]`
with `size` going to `s-1vcpu-1gb`. Stop if it shows anything else. After apply, copy
`terraform.tfstate` off the laptop, as in [Provision a fresh stack](#provision-a-fresh-stack).

Verify on ingest after it answers on SSH: `free -m` shows a total near 1000 MB, not near 450 MB.
