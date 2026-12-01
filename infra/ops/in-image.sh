#!/usr/bin/env bash
# Runs one command in the deployed image, with a memory limit (record 031).
#   in-image.sh MEMORY COMMAND [ARG...]      for example: in-image.sh 192m python -m ...
# The image is the digest-pinned reference in RW_IMAGE_FILE, written by the deploy (record 034).
# Each key named in RW_ENV_KEYS is passed by name only, so no value is on the docker command line.
# The container is named refinery-watch-<RW_JOB>. On TERM, as job.sh's time limit sends, the
# container is stopped too, not just the docker client.
set -euo pipefail

image_file="${RW_IMAGE_FILE:-/etc/refinery-watch/image}"
job="${RW_JOB:-job}"

[ $# -ge 2 ] || {
  echo "usage: in-image.sh MEMORY COMMAND [ARG...]" >&2
  exit 2
}
mem="$1"
shift
[[ "$mem" =~ ^[0-9]+m$ ]] || {
  echo "in-image: memory must look like 192m" >&2
  exit 2
}
[[ "$job" =~ ^[a-z0-9_]+$ ]] || {
  echo "in-image: RW_JOB must be lower case letters, digits and _" >&2
  exit 2
}
[ -r "$image_file" ] || {
  echo "in-image: $image_file not found; the deploy writes it" >&2
  exit 2
}
image="$(head -n 1 "$image_file" | tr -d '[:space:]')"
if ! [[ "$image" =~ ^[a-z0-9][a-z0-9./_-]*(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$ ]]; then
  echo "in-image: $image_file must hold one image reference pinned by digest" >&2
  exit 2
fi

name="refinery-watch-$job"
args=(run --rm --name "$name" --memory "$mem" --memory-swap "$mem")
args+=(--security-opt no-new-privileges:true)
for key in ${RW_ENV_KEYS:-}; do
  case "$key" in HC_URL_*) continue ;; esac
  [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
  args+=(-e "$key")
done

# A container still running under this name is a run that outlived its time limit: refuse, as a
# busy lock does. One that has exited is left over from a killed run and is removed.
state="$(docker inspect --type container -f '{{.State.Running}}' "$name" 2>/dev/null || true)"
if [ "$state" = true ]; then
  echo "in-image: container $name is still running; not starting another" >&2
  exit 75
fi
if [ -n "$state" ]; then
  docker rm "$name" >/dev/null 2>&1 || true
fi
docker "${args[@]}" "$image" "$@" &
pid=$!
stopped=0
trap 'stopped=1; docker stop -t 30 "$name" >/dev/null 2>&1 || true' TERM INT
rc=0
wait "$pid" || rc=$?
if [ "$stopped" -eq 1 ]; then
  rc=0
  wait "$pid" || rc=$?
fi
exit "$rc"
