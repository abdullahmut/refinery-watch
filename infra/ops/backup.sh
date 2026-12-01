#!/usr/bin/env bash
# Nightly database backup (record 033). Runs on the data Droplet as the deploy user.
#   1. pg_dump -Fc inside the Postgres container, over its local socket.
#   2. A manifest of row counts per table, read back from the dump itself.
#   3. age encryption of the dump to BACKUP_AGE_RECIPIENT. The private key is never on a VM.
#   4. Upload of both files to the backup bucket with curl's SigV4 signing. The keys reach curl
#      on stdin, never on its command line.
# Objects: daily/<db>-<stamp>.dump.age and daily/<db>-<stamp>.manifest.tsv, and on the first of
# the month the same two under monthly/. The bucket's lifecycle rules expire daily/ after 14 days
# and monthly/ after 400 days. The manifest holds table names and counts only, so it is not
# encrypted: it can be checked without the private key.
#   backup.sh [--stamp YYYYMMDDTHHMMSSZ]     the stamp defaults to now, in UTC
# Exit codes: 0 done, 1 failed, 2 usage or setting missing.
set -euo pipefail

container="${PG_CONTAINER:-refinery-watch-data-postgres-1}"
db="${PG_DATABASE:-refinery_watch}"
stamp=""

refuse() {
  echo "backup: $*" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --stamp)
      [ $# -ge 2 ] || refuse "usage: backup.sh [--stamp YYYYMMDDTHHMMSSZ]"
      stamp="$2"
      shift 2
      ;;
    *) refuse "usage: backup.sh [--stamp YYYYMMDDTHHMMSSZ]" ;;
  esac
done
stamp="${stamp:-$(date -u +%Y%m%dT%H%M%SZ)}"

missing=()
for name in OBJECT_STORE_ENDPOINT OBJECT_STORE_REGION OBJECT_STORE_BUCKET_BACKUP \
  OBJECT_STORE_BACKUP_ACCESS_KEY OBJECT_STORE_BACKUP_SECRET_KEY BACKUP_AGE_RECIPIENT; do
  [ -n "${!name:-}" ] || missing+=("$name")
done
[ ${#missing[@]} -eq 0 ] || refuse "set these: ${missing[*]}"
[[ "$stamp" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || refuse "--stamp must look like 20261201T033000Z"
[[ "$db" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || refuse "PG_DATABASE is not a plain database name"
[[ "$container" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || refuse "PG_CONTAINER is not a container name"
[[ "$OBJECT_STORE_ENDPOINT" =~ ^https://[A-Za-z0-9.:-]+$ ]] ||
  refuse "OBJECT_STORE_ENDPOINT must be https://host with no path"
[[ "$OBJECT_STORE_BUCKET_BACKUP" =~ ^[a-z0-9][a-z0-9.-]{1,62}$ ]] ||
  refuse "OBJECT_STORE_BUCKET_BACKUP is not a bucket name"
[[ "$BACKUP_AGE_RECIPIENT" =~ ^age1[0-9a-z]+$ ]] || refuse "BACKUP_AGE_RECIPIENT is not an age public key"
for tool in docker age curl awk; do
  command -v "$tool" >/dev/null || refuse "$tool is not installed"
done

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
chmod 700 "$work"
umask 077
dump="$work/db.dump"
name="$db-$stamp"

docker exec -u postgres "$container" pg_dump -Fc -d "$db" >"$dump"

# Each table's data is a COPY block in the plain-text form of the dump, one line per row.
docker exec -i -u postgres "$container" pg_restore --data-only -f - <"$dump" |
  awk '
    /^COPY .* FROM stdin;$/ {
      table = $0
      sub(/^COPY /, "", table)
      sub(/ (\(.*\) )?FROM stdin;$/, "", table)
      rows = 0
      inside = 1
      next
    }
    inside && $0 == "\\." { print table "\t" rows; inside = 0; next }
    inside { rows++ }
  ' | LC_ALL=C sort >"$work/manifest.tsv"
if [ ! -s "$work/manifest.tsv" ]; then
  echo "backup: the dump of $db holds no tables" >&2
  exit 1
fi

age -r "$BACKUP_AGE_RECIPIENT" -o "$dump.age" "$dump"
rm -f "$dump"

put() {
  curl -q -sS -f --retry 3 -K - -X PUT -T "$1" \
    "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_BACKUP/$2" <<CFG
user = "$OBJECT_STORE_BACKUP_ACCESS_KEY:$OBJECT_STORE_BACKUP_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
  echo "backup: uploaded $2 ($(wc -c <"$1" | tr -d ' ') bytes)"
}

prefixes=(daily)
[ "${stamp:6:2}" != "01" ] || prefixes+=(monthly)
for prefix in "${prefixes[@]}"; do
  # The manifest goes last, so a manifest in the bucket means its dump is complete.
  put "$dump.age" "$prefix/$name.dump.age"
  put "$work/manifest.tsv" "$prefix/$name.manifest.tsv"
done
echo "backup: done, $(wc -l <"$work/manifest.tsv" | tr -d ' ') tables"
