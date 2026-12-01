#!/usr/bin/env bash
# Full local live run: Postgres up, migrate, seed, fetch HP and EIA, fetch FIRMS when
# FIRMS_MAP_KEY is set, extract, build and send the note to NOTE_RECIPIENTS. Stops at the first
# failing step and names it; a flare failure only warns.
#   bash scripts/live-run.sh           the run
#   bash scripts/live-run.sh --check   checks the env file only
# Reads .env at the repo root, or ENV_FILE. Values are never printed.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
ENV_FILE="${ENV_FILE:-.env}"
STEP="start"

on_exit() {
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "live-run: FAILED at step '$STEP' (exit $rc). Nothing after it ran." >&2
  fi
}
trap on_exit EXIT

step() {
  STEP="$1"
  shift
  echo
  echo "== $(date -u +%H:%M:%SZ) $STEP"
  "$@"
}

PROTECTED='^(PATH|BASH_ENV|ENV|HOME|SHELL|IFS|PS4|CDPATH|SHELLOPTS|BASHOPTS|LD_[A-Z0-9_]*|PYTHON[A-Z0-9_]*|UV_[A-Z0-9_]*|VIRTUAL_ENV)$'

# Keys whose unquoted value held " #", so the rest was dropped as a comment.
CUT_KEYS=()

REQUIRED=(
  POSTGRES_PASSWORD PG_HOST PG_OWNER_PASSWORD PG_APP_PASSWORD
  CONTACT_EMAIL EIA_API_KEY REFINERIES_CSV_PATH
  OBJECT_STORE_ENDPOINT OBJECT_STORE_REGION OBJECT_STORE_BUCKET_RAW
  OBJECT_STORE_ACCESS_KEY OBJECT_STORE_SECRET_KEY
  ANTHROPIC_API_KEY RESEND_API_KEY NOTE_RECIPIENTS NOTE_FROM
)

load_env() {
  [ -f "$ENV_FILE" ] || { echo "live-run: $ENV_FILE not found. Copy .env.example and fill it in." >&2; return 2; }
  local line key value kept k
  while IFS= read -r line || [ -n "$line" ]; do
    while [[ "$line" == *$'\r' ]]; do line="${line%$'\r'}"; done
    case "$line" in ''|'#'*) continue ;; esac
    line="${line#export }"
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    value="${line#*=}"
    if ! [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
      echo "live-run: skipped a line in $ENV_FILE that is not KEY=value" >&2
      continue
    fi
    if [[ "$key" =~ $PROTECTED ]]; then
      echo "live-run: $key in $ENV_FILE is ignored" >&2
      continue
    fi
    # A later line for the same key replaces the value, so it also clears a warning.
    kept=()
    for k in ${CUT_KEYS[@]+"${CUT_KEYS[@]}"}; do [ "$k" = "$key" ] || kept+=("$k"); done
    CUT_KEYS=(${kept[@]+"${kept[@]}"})
    if [[ "$value" =~ ^\"([^\"]*)\"[[:space:]]*(#.*)?$ ]]; then
      value="${BASH_REMATCH[1]}"
    elif [[ "$value" =~ ^\'([^\']*)\'[[:space:]]*(#.*)?$ ]]; then
      value="${BASH_REMATCH[1]}"
    else
      # Unquoted: " #" starts a comment. Quote a value that contains " #".
      if [[ "$value" =~ [[:space:]]# ]]; then CUT_KEYS+=("$key"); fi
      value="${value%%[[:space:]]#*}"
      value="${value%"${value##*[![:space:]]}"}"
    fi
    export "$key=$value"
  done < "$ENV_FILE"
}

check_env() {
  local missing=() name
  for name in ${CUT_KEYS[@]+"${CUT_KEYS[@]}"}; do
    echo "live-run: WARN: $name has an unquoted ' #'; everything after it is read as a comment. Quote the value." >&2
  done
  for name in "${REQUIRED[@]}"; do
    [ -n "${!name:-}" ] || missing+=("$name")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "live-run: set these in $ENV_FILE: ${missing[*]}" >&2
    return 2
  fi
  case "$PG_HOST" in
    127.0.0.1|localhost) ;;
    *) echo "live-run: PG_HOST must be 127.0.0.1 or localhost for a local run" >&2; return 2 ;;
  esac
  if [ -n "${APP_DATABASE_URL:-}" ] || [ -n "${OWNER_DATABASE_URL:-}" ]; then
    echo "live-run: unset APP_DATABASE_URL and OWNER_DATABASE_URL; the run uses PG_* only" >&2
    return 2
  fi
  [ -f "$REFINERIES_CSV_PATH" ] || { echo "live-run: REFINERIES_CSV_PATH is not a file" >&2; return 2; }
  echo "env: all ${#REQUIRED[@]} required keys set"
}

check_full_run() {
  if [ "$ENV_FILE" != ".env" ]; then
    echo "live-run: a full run reads .env at the repo root, as make up does; ENV_FILE is for --check" >&2
    return 2
  fi
}

check_port() {
  docker info >/dev/null 2>&1 || { echo "live-run: Docker is not running" >&2; return 1; }
  local holders
  holders="$(docker ps --filter publish=5432 --format '{{.Names}}' | grep -v '^refinery-watch-local-' || true)"
  if [ -n "$holders" ]; then
    echo "live-run: port 5432 is held by: $holders. Stop it first (docker rm -f <name>)." >&2
    return 1
  fi
}

uvr() { uv run --locked "$@"; }

# Optional. FIRMS_MAP_KEY is not a required key: without it the flare fetch is skipped. A flare
# failure warns and the run goes on, so the signal never stops the note.
flare_fetch() {
  if [ -z "${FIRMS_MAP_KEY:-}" ]; then
    echo "skip: FIRMS_MAP_KEY is not set, flare fetch skipped"
    return 0
  fi
  if [ -z "${REFINERY_LOCATIONS_CSV_PATH:-}" ] || [ ! -f "$REFINERY_LOCATIONS_CSV_PATH" ]; then
    echo "skip: REFINERY_LOCATIONS_CSV_PATH is not a file, flare fetch skipped"
    return 0
  fi
  # The fetch runs whatever the circles step returned; it uses the footprints that exist.
  local rc=0
  uvr python -m refinery_watch.flare footprints --circles || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "live-run: WARN: flare circles failed (exit $rc); fetching with the footprints stored" >&2
  fi
  rc=0
  uvr python -m refinery_watch.flare fetch || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "live-run: WARN: flare fetch failed (exit $rc); the note goes on without new flare data" >&2
  fi
  return 0
}

# Exit 75 means another note run holds the note lock; this run sent nothing, and that is not a
# failure of the live run.
send_note() {
  local rc=0
  uvr python -m refinery_watch.note send || rc=$?
  if [ "$rc" -eq 75 ]; then
    echo "live-run: another note run is in progress; this run sent nothing. Check the note table."
    return 0
  fi
  return "$rc"
}

step "load and check $ENV_FILE" load_env
step "check required settings" check_env
if [ "${1:-}" = "--check" ]; then
  echo "live-run: check passed"
  exit 0
fi
step "check this is a full run on .env" check_full_run
step "check port 5432 is free" check_port
step "make up" make up
step "migrate" uvr python -m refinery_watch.db.migrate
step "seed sources" uvr python -m refinery_watch.db.seed sources
step "seed refineries" uvr python -m refinery_watch.db.seed refineries
step "fetch hp_news" uvr python -m refinery_watch.sources hp_news
step "fetch hp_refining" uvr python -m refinery_watch.sources hp_refining
step "fetch eia_wpsr" uvr python -m refinery_watch.sources eia_wpsr
step "fetch nasa_firms (flare signal)" flare_fetch
step "extract" uvr python -m refinery_watch.extract run
step "build and send the note" send_note
STEP="done"
echo
echo "live-run: done. The note step above says sent, already_sent or already_running."
echo "A fetch inside its interval logs status=skipped and fetches nothing."
