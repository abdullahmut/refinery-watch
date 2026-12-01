#!/usr/bin/env bash
# Runs one scheduled job (record 030): waits for its lock, loads the env file, pings Healthchecks
# (record 060), runs the command under a time limit and appends everything to the job's log.
#   job.sh [--lock NAME] [--hc KEY] [--wait SECONDS] [--timeout SECONDS] JOB -- COMMAND [ARG...]
# JOB names the log file and is the default lock. The ping URL is HC_URL_<KEY>, with KEY
# defaulting to JOB in upper case. An unset URL means no ping. A URL is never printed, because it
# holds the check's token, and it is never passed on to the command. --timeout sends TERM after
# that many seconds and KILL 60 seconds later; 0, the default, means no limit.
# Exit codes: the command's own, 124 or 137 after a timeout, 2 for usage or a missing env file,
# 75 when the lock stays busy.
set -euo pipefail
umask 027

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=infra/ops/env.sh
. "$here/env.sh"

env_file="${RW_ENV_FILE:-/opt/refinery-watch/.env}"
log_dir="${RW_LOG_DIR:-/var/log/refinery-watch}"
lock_dir="${RW_LOCK_DIR:-/run/lock}"
lock_busy=75

usage() {
  echo "usage: job.sh [--lock NAME] [--hc KEY] [--wait SECONDS] [--timeout SECONDS] JOB -- COMMAND [ARG...]" >&2
  exit 2
}

lock=""
hc=""
wait_s=3000
limit=0
while [ $# -gt 0 ]; do
  case "$1" in
    --lock | --hc | --wait | --timeout)
      [ $# -ge 2 ] || usage
      case "$1" in
        --lock) lock="$2" ;;
        --hc) hc="$2" ;;
        --wait) wait_s="$2" ;;
        --timeout) limit="$2" ;;
      esac
      shift 2
      ;;
    -*) usage ;;
    *) break ;;
  esac
done
[ $# -ge 3 ] && [ "$2" = "--" ] || usage
job="$1"
shift 2
lock="${lock:-$job}"
hc="${hc:-${job^^}}"
[[ "$job" =~ ^[a-z0-9_]+$ ]] || usage
[[ "$lock" =~ ^[a-z0-9_]+$ ]] || usage
[[ "$hc" =~ ^[A-Z0-9_]+$ ]] || usage
[[ "$wait_s" =~ ^[0-9]+$ ]] || usage
[[ "$limit" =~ ^[0-9]+$ ]] || usage

mkdir -p "$log_dir"
exec >>"$log_dir/$job.log" 2>&1

say() { printf '%s job=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$job" "$*"; }

if ! load_env "$env_file"; then
  say "not run: env file missing"
  exit 2
fi

hc_var="HC_URL_$hc"
hc_url="${!hc_var:-}"
if [ -z "$hc_url" ]; then
  say "no ping: $hc_var is not set"
elif ! [[ "$hc_url" =~ ^https://[^[:space:]\"\\]+$ ]]; then
  say "no ping: $hc_var is not an https URL"
  hc_url=""
fi
for name in $(compgen -v HC_URL_ || true); do unset "$name"; done
kept=""
for key in $RW_ENV_KEYS; do
  case "$key" in HC_URL_*) ;; *) kept="${kept:+$kept }$key" ;; esac
done
export RW_ENV_KEYS="$kept"
export RW_JOB="$job"

rid="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || true)"

# ping SUFFIX [BODY]. The URL reaches curl on stdin, so it is not in the process list either.
ping() {
  [ -n "$hc_url" ] || return 0
  local url="$hc_url$1" rc=0
  [ -z "$rid" ] || url="$url?rid=$rid"
  local args=(-q -fsS -m 10 --retry 3 -o /dev/null -K -)
  [ $# -lt 2 ] || args+=(--data-raw "$2")
  curl "${args[@]}" 2>/dev/null <<CFG || rc=$?
url = "$url"
CFG
  [ "$rc" -eq 0 ] || say "ping ${1:-/success} failed: curl exit $rc"
}

mkdir -p "$lock_dir"
exec 9>>"$lock_dir/refinery-watch-$lock.lock"
if ! flock -w "$wait_s" 9; then
  say "not run: lock $lock still busy after ${wait_s}s"
  ping /fail "job=$job exit=$lock_busy lock busy"
  exit "$lock_busy"
fi

run=("$@")
[ "$limit" -eq 0 ] || run=(timeout --kill-after=60 "$limit" "$@")

ping /start
say "start: $*"
started=$SECONDS
rc=0
"${run[@]}" 9>&- || rc=$?
say "end: exit=$rc seconds=$((SECONDS - started))"
if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
  say "stopped: over the ${limit}s limit"
fi
if [ "$rc" -eq 0 ]; then
  ping ""
else
  ping /fail "job=$job exit=$rc"
fi
exit "$rc"
