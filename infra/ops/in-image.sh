#!/usr/bin/env bash
# Runs one command in the deployed image, with a memory limit (record 031).
#   in-image.sh MEMORY COMMAND [ARG...]      for example: in-image.sh 192m python -m ...
# The image is the digest-pinned reference in RW_IMAGE_FILE, written by the deploy (record 034).
# Each key named in RW_ENV_KEYS is passed by name only, so no value is on the docker command line.
set -euo pipefail

IMAGE_FILE="${RW_IMAGE_FILE:-/etc/refinery-watch/image}"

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
[ -r "$IMAGE_FILE" ] || {
  echo "in-image: $IMAGE_FILE not found; the deploy writes it" >&2
  exit 2
}
image="$(head -n 1 "$IMAGE_FILE" | tr -d '[:space:]')"
if ! [[ "$image" =~ ^[a-z0-9][a-z0-9./_-]*(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$ ]]; then
  echo "in-image: $IMAGE_FILE must hold one image reference pinned by digest" >&2
  exit 2
fi

args=(run --rm --memory "$mem" --memory-swap "$mem" --security-opt no-new-privileges:true)
for key in ${RW_ENV_KEYS:-}; do
  case "$key" in HC_URL_*) continue ;; esac
  [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
  args+=(-e "$key")
done
exec docker "${args[@]}" "$image" "$@"
