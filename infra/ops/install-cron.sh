#!/usr/bin/env bash
# Installs one role's schedule as /etc/cron.d/refinery-watch, the job log directory and its
# logrotate rule. Run as root on the Droplet, from the checkout: install-cron.sh ingest|app|data
# Every schedule is in UTC, so a host whose clock zone is not UTC is refused (record 030).
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
role="${1:-}"
case "$role" in
  ingest | app | data) ;;
  *)
    echo "usage: install-cron.sh ingest|app|data" >&2
    exit 2
    ;;
esac
if [ "$(id -u)" != 0 ]; then
  echo "install-cron: run as root" >&2
  exit 2
fi
offset="$(env -u TZ date +%z)"
if [ "$offset" != "+0000" ]; then
  echo "install-cron: host clock is at $offset, not UTC. Run: timedatectl set-timezone Etc/UTC" >&2
  exit 3
fi

install -d -m 0755 -o deploy -g deploy /var/log/refinery-watch
install -m 0644 -o root -g root "$repo/infra/ops/logrotate.conf" /etc/logrotate.d/refinery-watch
install -m 0644 -o root -g root "$repo/infra/cron/$role.cron" /etc/cron.d/refinery-watch
echo "install-cron: $role schedule installed as /etc/cron.d/refinery-watch"
