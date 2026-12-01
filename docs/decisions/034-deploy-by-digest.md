# 034: Deploy by image digest with build provenance

Date: 2026-11-11

## Context

Each VM must run exactly the image that CI built from a reviewed release tag. The operator deploys
by hand from the laptop. Image tags in a registry can be moved, and the VMs should hold no registry
credentials.

## Options

- Build on each VM from a git pull. No registry. The cost is a build on a 512 MB box and no record
  of what was built.
- Push to GHCR and pull by tag. Simple. The cost is that a moved tag changes what runs.
- Push to GHCR, pull by digest, and check before the pull that GitHub's build provenance ties that
  digest to this repo, this workflow and the tag's commit.
- An updater on each box that pulls new images by itself. That takes the deploy out of the
  operator's hands.

## Decision

On a `vX.Y.Z` tag that is on main, CI runs the checks, builds one linux/amd64 image, pushes it to
GHCR under the tag, and records a build provenance attestation for its digest. Only that job can
write packages or attestations. Every other job keeps a read-only token.

The operator runs `make deploy` for one box at a time. The script checks the tag's signature,
resolves the tag to a digest, and runs `gh attestation verify` against the repo, the workflow, the
tag and the commit. Then it connects over SSH. The box checks out the tag, confirms it is the same
commit, pulls the image by digest, installs the crontab, and runs a health check. If the check
fails, the box goes back to the previous digest and commit. The package is public, so the boxes
pull without a token.

## Consequences

What runs on a box is always a digest that can be traced to one commit and one CI run. A moved tag
or a pushed image that did not come from CI fails verification. The operator needs `gh` and a tag
signing key on the laptop. To undo, drop the attestation step and pull the digest printed in the
CI summary.

## Amendment, 2026-12-01

The ingest Droplet is now 1 GB (record 056). The deploy runs on each box, not
from the laptop. The operator connects to the box by hand, checks out the release tag and runs
`sudo bash scripts/deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<digest>`. The script never
connects to another host. It pulls by digest, refuses a tag and any owner other than the
checkout's origin remote, checks that the pulled image
carries that digest, is linux/amd64 and carries an `org.opencontainers.image.revision` label equal
to the checked-out commit, and runs its job command with no network. Then it writes the ref to
`/etc/refinery-watch/image` and keeps the one before it in `image.previous` for `--rollback`.
`gh attestation verify` runs on the laptop against the digest from the CI summary, before the
deploy, and again on the box if `gh` is installed there. The crontab is installed separately by
`infra/ops/install-cron.sh` (record 030), on a new box or when `infra/cron/` changed. The tag
signature check and the health check are not built yet.
