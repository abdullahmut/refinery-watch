#!/usr/bin/env bash
# Runs on a Droplet. Pulls a release image by digest, checks it and makes it the image that cron
# jobs run. It never connects to another host.
#   sudo bash scripts/deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<64 hex>
#   sudo bash scripts/deploy.sh --rollback
#   bash scripts/deploy.sh --status
# The ref cron uses is the one line in $STATE_DIR/image. The ref before it is in image.previous.
# Jobs are short-lived containers, so nothing is restarted: the next job run uses the new ref.
# The checkout this script runs from must be at the commit the image was built from.
set -euo pipefail

STATE_DIR="${RW_STATE_DIR:-/etc/refinery-watch}"
CURRENT="$STATE_DIR/image"
PREVIOUS="$STATE_DIR/image.previous"
HISTORY="$STATE_DIR/deploy.log"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REF_RE='^ghcr\.io/[a-z0-9][a-z0-9-]*/refinery-watch@sha256:[0-9a-f]{64}$'
REVISION_LABEL='org.opencontainers.image.revision'

die() {
  echo "deploy: $*" >&2
  exit 1
}

usage() {
  echo "usage: deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<64 hex> | --rollback | --status" >&2
  exit 2
}

# Prints the ref in a state file, or nothing if the file is absent. A bad ref stops the script.
read_ref() {
  local file="$1" ref
  [ -f "$file" ] || return 0
  ref="$(head -n 1 "$file")"
  [[ "$ref" =~ $REF_RE ]] || die "$file does not hold an image digest ref. Fix it by hand."
  printf '%s' "$ref"
}

write_ref() {
  local file="$1" ref="$2"
  printf '%s\n' "$ref" >"$file.tmp"
  chmod 0644 "$file.tmp"
  mv -f "$file.tmp" "$file"
}

check_host() {
  [ "$(date +%z)" = "+0000" ] || die "host time is not UTC. Cron times assume UTC."
  mkdir -p "$STATE_DIR"
  [ -w "$STATE_DIR" ] || die "cannot write $STATE_DIR. Run with sudo."
}

# Pulls the ref and stops unless it is the digest asked for, built for linux/amd64 from the
# commit checked out here, and its job entry point starts with no network.
pull_and_check() {
  local ref="$1" digests platform revision head
  echo "deploy: pulling $ref"
  docker pull --quiet "$ref" >/dev/null || die "pull failed for $ref"
  digests="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$ref")"
  grep -qxF "$ref" <<<"$digests" || die "pulled image does not carry digest ${ref#*@}"
  platform="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref")"
  [ "$platform" = "linux/amd64" ] || die "image is $platform, not linux/amd64"
  revision="$(docker image inspect --format "{{index .Config.Labels \"$REVISION_LABEL\"}}" "$ref")"
  [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || die "image has no $REVISION_LABEL label"
  head="$(git -c safe.directory="$REPO_DIR" -C "$REPO_DIR" rev-parse HEAD)"
  if [ "$revision" != "$head" ]; then
    die "image is from commit $revision but $REPO_DIR is at $head. Check out the release tag first."
  fi
  docker run --rm --network none --memory 192m "$ref" python -m refinery_watch.sources --help \
    >/dev/null \
    || die "image failed to start its job entry point"
}

log_history() {
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" >>"$HISTORY"
}

deploy() {
  local ref="$1" current
  check_host
  current="$(read_ref "$CURRENT")"
  read_ref "$PREVIOUS" >/dev/null
  pull_and_check "$ref"
  if [ "$current" = "$ref" ]; then
    echo "deploy: $ref is already current"
    return 0
  fi
  if [ -n "$current" ]; then
    write_ref "$PREVIOUS" "$current"
  fi
  write_ref "$CURRENT" "$ref"
  log_history deploy "$ref"
  echo "deploy: current is $ref"
}

rollback() {
  local current previous
  check_host
  current="$(read_ref "$CURRENT")"
  previous="$(read_ref "$PREVIOUS")"
  [ -n "$previous" ] || die "no previous image in $PREVIOUS"
  [ -n "$current" ] || die "no current image in $CURRENT"
  pull_and_check "$previous"
  write_ref "$PREVIOUS" "$current"
  write_ref "$CURRENT" "$previous"
  log_history rollback "$previous"
  echo "deploy: rolled back. Current is $previous"
}

status() {
  local current previous
  current="$(read_ref "$CURRENT")"
  previous="$(read_ref "$PREVIOUS")"
  echo "current:  ${current:-none}"
  echo "previous: ${previous:-none}"
}

[ "$#" -eq 1 ] || usage
case "$1" in
  --rollback) rollback ;;
  --status) status ;;
  -*) usage ;;
  *)
    [[ "$1" =~ $REF_RE ]] \
      || die "give the image by digest: ghcr.io/OWNER/refinery-watch@sha256:<64 hex>. Tags are refused."
    deploy "$1"
    ;;
esac
