#!/usr/bin/env bash
# Restores one backup made by backup.sh into a Postgres container, then checks every table's row
# count against the backup's manifest (record 033).
#   restore.sh --target DB --identity AGE_KEY_FILE (--key OBJECT_KEY | --file PATH) [--force-prod]
# --key downloads daily/... or monthly/... from the backup bucket with the OBJECT_STORE_BACKUP_*
# keys from the environment. --file reads a downloaded .dump.age, with its .manifest.tsv beside it.
#
# Safety rule. Nothing is ever dropped or overwritten:
#   - The target must start with restore_ and must not exist yet. It is created here.
#   - The production name (PG_DATABASE, default refinery_watch) is refused unless --force-prod is
#     given. Even then the database must already exist and hold no tables, as it does on a rebuilt
#     data Droplet straight after the init script.
# Exit codes: 0 restored and matches the manifest, 1 failed or does not match, 2 usage or setting,
# 3 refused by the safety rule.
set -euo pipefail

CONTAINER="${PG_CONTAINER:-refinery-watch-data-postgres-1}"
PROD="${PG_DATABASE:-refinery_watch}"
KEY_FORM='^(daily|monthly)/[a-z0-9_]+-[0-9]{8}T[0-9]{6}Z\.dump\.age$'

usage() {
  echo "usage: restore.sh --target DB --identity AGE_KEY_FILE (--key OBJECT_KEY | --file PATH) [--force-prod]" >&2
  exit 2
}
refuse() {
  echo "restore: refused: $*" >&2
  exit 3
}
fail() {
  echo "restore: $*" >&2
  exit "${2:-1}"
}

target="" identity="" key="" file="" force_prod=0
while [ $# -gt 0 ]; do
  case "$1" in
    --target | --identity | --key | --file)
      [ $# -ge 2 ] || usage
      case "$1" in
        --target) target="$2" ;;
        --identity) identity="$2" ;;
        --key) key="$2" ;;
        --file) file="$2" ;;
      esac
      shift 2
      ;;
    --force-prod)
      force_prod=1
      shift
      ;;
    *) usage ;;
  esac
done
[ -n "$target" ] && [ -n "$identity" ] || usage
if { [ -n "$key" ] && [ -n "$file" ]; } || { [ -z "$key" ] && [ -z "$file" ]; }; then usage; fi
[[ "$target" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || fail "--target is not a plain database name" 2

if [ "$target" = "$PROD" ]; then
  [ "$force_prod" -eq 1 ] || refuse "$target is the production database; add --force-prod to restore into it"
elif [[ "$target" != restore_* ]]; then
  refuse "the target must start with restore_ or be the production name with --force-prod"
fi
[ -r "$identity" ] || fail "--identity file not readable" 2
if [ -n "$key" ]; then
  [[ "$key" =~ $KEY_FORM ]] || fail "--key must look like daily/<db>-<stamp>.dump.age" 2
else
  [[ "$file" == *.dump.age ]] || fail "--file must end in .dump.age" 2
  [ -r "$file" ] || fail "--file not readable" 2
  [ -r "${file%.dump.age}.manifest.tsv" ] || fail "no manifest beside --file" 2
fi
[[ "$CONTAINER" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || fail "PG_CONTAINER is not a container name" 2
for tool in docker age; do
  command -v "$tool" >/dev/null || fail "$tool is not installed" 2
done

sql() { docker exec -i -u postgres "$CONTAINER" psql -X -q -v ON_ERROR_STOP=1 -At "$@"; }

exists="$(sql -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = '$target'")"
if [ "$target" = "$PROD" ]; then
  [ "$exists" = 1 ] || refuse "$target does not exist; create it with the init script first"
  tables="$(sql -d "$target" -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_%'")"
  [ "$tables" = 0 ] || refuse "$target holds $tables tables; it is never overwritten"
else
  [ "$exists" = 0 ] || refuse "$target already exists; pick a new restore_ name"
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
chmod 700 "$work"
umask 077

get() {
  curl -sS -f --retry 3 -K - -o "$2" \
    "$OBJECT_STORE_ENDPOINT/$OBJECT_STORE_BUCKET_BACKUP/$1" <<CFG
user = "$OBJECT_STORE_BACKUP_ACCESS_KEY:$OBJECT_STORE_BACKUP_SECRET_KEY"
aws-sigv4 = "aws:amz:$OBJECT_STORE_REGION:s3"
header = "x-amz-content-sha256: UNSIGNED-PAYLOAD"
CFG
}

if [ -n "$key" ]; then
  missing=()
  for name in OBJECT_STORE_ENDPOINT OBJECT_STORE_REGION OBJECT_STORE_BUCKET_BACKUP \
    OBJECT_STORE_BACKUP_ACCESS_KEY OBJECT_STORE_BACKUP_SECRET_KEY; do
    [ -n "${!name:-}" ] || missing+=("$name")
  done
  [ ${#missing[@]} -eq 0 ] || fail "set these: ${missing[*]}" 2
  command -v curl >/dev/null || fail "curl is not installed" 2
  get "$key" "$work/db.dump.age"
  get "${key%.dump.age}.manifest.tsv" "$work/manifest.tsv"
else
  cp "$file" "$work/db.dump.age"
  cp "${file%.dump.age}.manifest.tsv" "$work/manifest.tsv"
fi

age -d -i "$identity" -o "$work/db.dump" "$work/db.dump.age"
rm -f "$work/db.dump.age"

if [ "$target" != "$PROD" ]; then
  sql -d postgres -c "CREATE DATABASE $target"
fi
docker exec -i -u postgres "$CONTAINER" pg_restore --exit-on-error -d "$target" <"$work/db.dump" ||
  fail "pg_restore failed; $target is left as it is, drop it by hand"

sql -d "$target" >"$work/restored.tsv" <<'SQL'
SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) || chr(9) ||
  (xpath('/row/c/text()', query_to_xml(
    format('SELECT count(*) AS c FROM ONLY %I.%I', n.nspname, c.relname), false, true, '')))[1]::text
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_%'
SQL
tr -d '\r' <"$work/restored.tsv" | LC_ALL=C sort >"$work/restored.sorted"
tr -d '\r' <"$work/manifest.tsv" | LC_ALL=C sort >"$work/manifest.sorted"
if ! diff "$work/manifest.sorted" "$work/restored.sorted" >"$work/diff"; then
  echo "restore: $target does not match the manifest (< manifest, > restored):" >&2
  grep '^[<>]' "$work/diff" >&2 || true
  exit 1
fi
echo "restore: $target matches the manifest, $(wc -l <"$work/manifest.sorted" | tr -d ' ') tables"
