"""Checks every GitHub Actions workflow and the release workflow by parsing them. No network."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
WORKFLOWS: Final[list[Path]] = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
RELEASE_TEXT: Final[str] = (ROOT / ".github" / "workflows" / "release.yml").read_text(
    encoding="utf-8"
)
RELEASE: Final[dict[Any, Any]] = yaml.safe_load(RELEASE_TEXT)
IMAGE: Final[dict[str, Any]] = RELEASE["jobs"]["image"]


def uses(node: object) -> Iterator[str]:
    """Yield every `uses:` value anywhere in a parsed workflow."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                yield value
            else:
                yield from uses(value)
    elif isinstance(node, list):
        for item in node:
            yield from uses(item)


def step(uses_prefix: str) -> dict[str, Any]:
    found = [s for s in IMAGE["steps"] if str(s.get("uses", "")).startswith(uses_prefix)]
    assert len(found) == 1, uses_prefix
    only: dict[str, Any] = found[0]
    return only


def test_workflows_found() -> None:
    assert {p.name for p in WORKFLOWS} >= {"ci.yml", "release.yml"}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_commit(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    refs = list(uses(yaml.safe_load(text)))
    assert refs
    for ref in refs:
        if ref.startswith("./"):
            continue
        assert re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}", ref), ref
    for line in text.splitlines():
        if re.search(r"\buses: [^.]\S*@", line):
            assert re.search(r"@[0-9a-f]{40} # v\d+\.\d+\.\d+$", line), line


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_only_the_github_token_is_used(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert set(re.findall(r"secrets\.(\w+)", text)) <= {"GITHUB_TOKEN"}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_default_token_is_read_only(path: Path) -> None:
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["permissions"] == {"contents": "read"}


def test_release_runs_on_version_tags_only() -> None:
    assert RELEASE[True] == {"push": {"tags": ["v*.*.*"]}}
    check = next(s for s in IMAGE["steps"] if s.get("name") == "Check the tag")
    assert "^v[0-9]+\\.[0-9]+\\.[0-9]+$" in check["run"]
    assert "merge-base --is-ancestor" in check["run"]


def test_release_waits_for_the_checks() -> None:
    assert RELEASE["jobs"]["checks"]["uses"] == "./.github/workflows/ci.yml"
    assert RELEASE["jobs"]["checks"]["permissions"] == {"contents": "read"}
    assert IMAGE["needs"] == "checks"


def test_only_the_image_job_can_write() -> None:
    assert IMAGE["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }


def test_checkout_keeps_no_credentials() -> None:
    assert step("actions/checkout@")["with"]["persist-credentials"] is False


def test_image_is_pushed_to_ghcr_with_version_and_commit_tags() -> None:
    build = step("docker/build-push-action@")["with"]
    assert build["push"] is True
    assert build["platforms"] == "linux/amd64"
    assert build["tags"].splitlines() == [
        "${{ env.IMAGE }}:${{ github.ref_name }}",
        "${{ env.IMAGE }}:${{ env.REVISION }}",
    ]
    assert "org.opencontainers.image.revision=${{ env.REVISION }}" in build["labels"]
    assert 'IMAGE=ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/refinery-watch"' in RELEASE_TEXT
    assert step("docker/login-action@")["with"]["registry"] == "ghcr.io"


def test_revision_is_the_peeled_tag_commit_not_github_sha() -> None:
    check = next(s for s in IMAGE["steps"] if s.get("name") == "Check the tag")
    assert "revision=\"$(git rev-parse 'HEAD^{commit}')\"" in check["run"]
    assert 'merge-base --is-ancestor "$revision" origin/main' in check["run"]
    assert 'echo "REVISION=$revision" >> "$GITHUB_ENV"' in check["run"]
    assert "github.sha" not in RELEASE_TEXT
    assert "GITHUB_SHA" not in RELEASE_TEXT


def test_digest_is_attested_and_written_to_the_summary() -> None:
    attest = step("actions/attest-build-provenance@")["with"]
    assert attest["subject-digest"] == "${{ steps.build.outputs.digest }}"
    summary = IMAGE["steps"][-1]
    assert summary["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    assert "$GITHUB_STEP_SUMMARY" in summary["run"]
    assert "scripts/deploy.sh $IMAGE@$DIGEST" in summary["run"]
    assert "${{" not in summary["run"]
