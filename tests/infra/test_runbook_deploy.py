"""Checks that the runbook's deploy steps match the image and the deploy script."""

from pathlib import Path
from typing import Final

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
TEXT: Final[str] = (ROOT / "docs" / "runbook.md").read_text(encoding="utf-8")


def section(heading: str) -> str:
    return " ".join(TEXT.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0].split())


def test_deploy_section_is_indexed() -> None:
    assert "- [Deploy](#deploy):" in TEXT


def test_job_command_matches_the_image_contract() -> None:
    deploy = section("## Deploy")
    assert "The image has no entry point." in deploy
    assert "`docker run IMAGE python -m refinery_watch.<module> [args]`" in deploy


def test_deploy_says_why_nothing_restarts_and_when_not_to_run() -> None:
    deploy = section("## Deploy")
    assert "A deploy restarts nothing, because every job today is a short-lived container" in deploy
    assert "record 056 poll service" in deploy
    assert "`deploy.sh` must also recreate that service" in deploy
    assert "Do not deploy from 01:00 to 03:00 UTC, when the note runs." in deploy


def test_public_package_warning() -> None:
    deploy = section("## Deploy")
    assert "A public image publishes `src/`." in deploy
    assert "`read:packages`" in deploy


def test_deploy_and_rollback_commands() -> None:
    deploy = section("## Deploy")
    assert "sudo bash scripts/deploy.sh ghcr.io/OWNER/refinery-watch@sha256:<digest>" in deploy
    assert "sudo bash scripts/deploy.sh --rollback" in deploy
    assert "gh attestation verify oci://ghcr.io/OWNER/refinery-watch@sha256:<digest>" in deploy


def test_deploy_hands_the_schedule_to_install_cron() -> None:
    deploy = section("## Deploy")
    assert "`deploy.sh` only writes the image ref. It does not touch the crontab." in deploy
    assert "sudo infra/ops/install-cron.sh <ingest|app|data>" in deploy
    assert "(#scheduled-jobs-and-pings)" in deploy
    assert "written by `scripts/deploy.sh` (see [Deploy](#deploy))" in section(
        "## Scheduled jobs and pings"
    )


def test_resize_names_plan_as_the_step_that_reads_vars_and_state() -> None:
    resize = section("### Move ingest to 1 GB")
    assert "`plan` reads `infra/terraform/terraform.tfvars` and the local state" in resize
    assert "terraform -chdir=infra/terraform plan -out=ingest-1gb.tfplan" in resize
    assert "terraform -chdir=infra/terraform apply ingest-1gb.tfplan" in resize
