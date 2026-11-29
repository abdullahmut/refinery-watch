#!/usr/bin/env bash
# Full local live run: Postgres up, migrate, seed, fetch HP and EIA, extract, build and send the
# note to NOTE_RECIPIENTS. Stops at the first failing step and names it.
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

REQUIRED=(
  POSTGRES_PASSWORD PG_HOST PG_OWNER_PASSWORD PG_APP_PASSWORD
  CONTACT_EMAIL EIA_API_KEY REFINERIES_CSV_PATH
  OBJECT_STORE_ENDPOINT OBJECT_STORE_REGION OBJECT_STORE_BUCKET_RAW
  OBJECT_STORE_ACCESS_KEY OBJECT_STORE_SECRET_KEY
  ANTHROPIC_API_KEY RESEND_API_KEY NOTE_RECIPIENTS NOTE_FROM
)

load_env() {
  [ -f "$ENV_FILE" ] || { echo "live-run: $ENV_FILE not found. Copy .env.example and fill it in." >&2; return 2; }
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    while [[ "$line" == *$'\r' ]]; do line="${line%$'\r'}"; done
    case "$line" in ''|'#'*) continue ;; esac
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
    if [[ "$value" == \"*\" || "$value" == \'*\' ]]; then
      value="${value:1:${#value}-2}"
    fi
    export "$key=$value"
  done < "$ENV_FILE"
}

check_env() {
  local missing=() name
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

check_port() {
  local holders
  holders="$(docker ps --filter publish=5432 --format '{{.Names}}' | grep -v '^refinery-watch-local-' || true)"
  if [ -n "$holders" ]; then
    echo "live-run: port 5432 is held by: $holders. Stop it first (docker rm -f <name>)." >&2
    return 1
  fi
}

uvr() { uv run --locked "$@"; }

step "load and check $ENV_FILE" load_env
step "check required settings" check_env
if [ "${1:-}" = "--check" ]; then
  echo "live-run: check passed"
  exit 0
fi
step "check port 5432 is free" check_port
step "make up" make up
step "migrate" uvr python -m refinery_watch.db.migrate
step "seed sources" uvr python -m refinery_watch.db.seed sources
step "seed refineries" uvr python -m refinery_watch.db.seed refineries
step "fetch hp_news" uvr python -m refinery_watch.sources hp_news
step "fetch hp_refining" uvr python -m refinery_watch.sources hp_refining
step "fetch eia_wpsr" uvr python -m refinery_watch.sources eia_wpsr
step "extract" uvr python -m refinery_watch.extract run
step "build and send the note" uvr python -m refinery_watch.note send
STEP="done"
echo
echo "live-run: done. Note sent to NOTE_RECIPIENTS."
