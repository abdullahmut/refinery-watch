#!/usr/bin/env bash
# Runs on a Droplet. Pulls a release image by digest, checks it and makes it the image that cron
# jobs run. It never logs in to another host.
#   sudo bash scripts/deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<64 hex>
#   sudo bash scripts/deploy.sh --rollback
#   bash scripts/deploy.sh --status
# OWNER must be the owner of this checkout's origin remote.
# The ref cron uses is the one line in $STATE_DIR/image. The ref before it is in image.previous.
# Every job is a short-lived container, so nothing is restarted: the next job run uses the new
# ref. A long-running Compose service on the image would need recreating here.
# The checkout this script runs from must be at the commit the image was built from.
set -euo pipefail

STATE_DIR="${RW_STATE_DIR:-/etc/refinery-watch}"
GH="${RW_GH:-gh}"
CURRENT="$STATE_DIR/image"
PREVIOUS="$STATE_DIR/image.previous"
HISTORY="$STATE_DIR/deploy.log"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REVISION_LABEL='org.opencontainers.image.revision'
OWNER=""
REF_RE=""

die() {
  echo "deploy: $*" >&2
  exit 1
}

usage() {
  echo "usage: deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<64 hex> | --rollback | --status" >&2
  exit 2
}

repo_git() {
  git -c safe.directory="$REPO_DIR" -c core.fsmonitor=false -C "$REPO_DIR" "$@"
}

# Sets OWNER and REF_RE from the origin remote, so only this repo's images are accepted.
load_owner() {
  local url
  url="$(repo_git remote get-url origin)" || die "no origin remote in $REPO_DIR"
  if [[ "$url" =~ ^(https://github\.com/|git@github\.com:)([A-Za-z0-9-]+)/refinery-watch(\.git)?$ ]]; then
    OWNER="${BASH_REMATCH[2],,}"
  else
    die "origin remote is not a GitHub refinery-watch repo: $url"
  fi
  REF_RE="^ghcr\\.io/${OWNER}/refinery-watch@sha256:[0-9a-f]{64}\$"
}

# Prints the ref in a state file, or nothing if the file is absent. A bad ref stops the script.
read_ref() {
  local file="$1" ref
  [ -f "$file" ] || return 0
  ref="$(head -n 1 "$file")"
  [[ "$ref" =~ $REF_RE ]] || die "$file does not hold a ghcr.io/$OWNER digest ref. Fix it by hand."
  printf '%s' "$ref"
}

write_ref() {
  local file="$1" ref="$2" tmp
  tmp="$(mktemp "$STATE_DIR/.ref.XXXXXX")"
  printf '%s\n' "$ref" >"$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$file"
}

check_host() {
  [ "$(date +%z)" = "+0000" ] || die "host time is not UTC. Cron times assume UTC."
  mkdir -p "$STATE_DIR"
  [ -w "$STATE_DIR" ] || die "cannot write $STATE_DIR. Run with sudo."
}

# Held until the script exits.
take_lock() {
  exec 9>"$STATE_DIR/.lock"
  flock -n 9 || die "another deploy is running"
}

check_attestation() {
  local ref="$1"
  if command -v "$GH" >/dev/null 2>&1; then
    "$GH" attestation verify "oci://$ref" --repo "$OWNER/refinery-watch" >/dev/null \
      || die "attestation check failed for $ref"
  else
    echo "deploy: gh not found, so attestation was not checked on this box"
  fi
}

# Pulls the ref and stops unless it is the digest asked for, built for linux/amd64 from the
# commit checked out here, attested if gh is present, and its job command starts with no network.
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
  head="$(repo_git rev-parse HEAD)"
  if [ "$revision" != "$head" ]; then
    die "image is from commit $revision but $REPO_DIR is at $head. Check out the release tag first."
  fi
  check_attestation "$ref"
  docker run --rm --network none --memory 192m "$ref" python -m refinery_watch.sources --help \
    >/dev/null \
    || die "image failed to start its job command"
}

log_history() {
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" >>"$HISTORY"
}

deploy() {
  local ref="$1" current
  check_host
  take_lock
  current="$(read_ref "$CURRENT")"
  read_ref "$PREVIOUS" >/dev/null
  pull_and_check "$ref"
  if [ "$current" = "$ref" ]; then
    echo "deploy: $ref is already current"
    return 0
  fi
  log_history deploy "$ref"
  # A stop between the two writes leaves the old ref current.
  if [ -n "$current" ]; then
    write_ref "$PREVIOUS" "$current"
  fi
  write_ref "$CURRENT" "$ref"
  echo "deploy: current is $ref"
}

rollback() {
  local current previous
  check_host
  take_lock
  current="$(read_ref "$CURRENT")"
  previous="$(read_ref "$PREVIOUS")"
  [ -n "$previous" ] || die "no previous image in $PREVIOUS"
  [ -n "$current" ] || die "no current image in $CURRENT"
  pull_and_check "$previous"
  log_history rollback "$previous"
  # The good ref goes live first. A stop between the two writes leaves it current.
  write_ref "$CURRENT" "$previous"
  write_ref "$PREVIOUS" "$current"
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
load_owner
case "$1" in
  --rollback) rollback ;;
  --status) status ;;
  -*) usage ;;
  *)
    [[ "$1" =~ $REF_RE ]] \
      || die "give the image by digest: ghcr.io/$OWNER/refinery-watch@sha256:<64 hex>. Other owners and tags are refused."
    deploy "$1"
    ;;
esac
