"""Runs scripts/deploy.sh with docker and git stubbed on PATH. No network, no docker."""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
SCRIPT: Final[Path] = ROOT / "scripts" / "deploy.sh"
BASH: Final[str | None] = shutil.which("bash")
COMMIT_A: Final[str] = "a" * 40
COMMIT_B: Final[str] = "b" * 40
REF_A: Final[str] = "ghcr.io/owner/refinery-watch@sha256:" + "1" * 64
REF_B: Final[str] = "ghcr.io/owner/refinery-watch@sha256:" + "2" * 64

DOCKER_STUB: Final[str] = """#!/usr/bin/env bash
echo "docker $*" >> "$STUB_LOG"
ref="${@: -1}"
case "$1" in
  pull) [ -z "${STUB_PULL_FAIL:-}" ] || exit 1 ;;
  image)
    case "$*" in
      *RepoDigests*) printf '%s\\n' "${STUB_REPO_DIGEST:-$ref}" ;;
      *Architecture*) echo "${STUB_PLATFORM:-linux/amd64}" ;;
      *revision*) echo "${STUB_REVISION:-}" ;;
    esac ;;
  run) [ -z "${STUB_RUN_FAIL:-}" ] || exit 1 ;;
esac
exit 0
"""

GIT_STUB: Final[str] = """#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
case "$*" in *"rev-parse HEAD"*) echo "$STUB_HEAD" ;; esac
exit 0
"""

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not found")


@dataclass
class Box:
    state: Path
    log: Path
    env: dict[str, str]

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        assert BASH is not None
        full = {**self.env, **env}
        prefix = 'PATH="$(cygpath -u "$STUB_BIN" 2>/dev/null || printf %s "$STUB_BIN"):$PATH"'
        quoted = " ".join(f'"{a}"' for a in args)
        return subprocess.run(  # noqa: S603
            [BASH, "-c", f'{prefix} bash "{SCRIPT.as_posix()}" {quoted}'],
            capture_output=True,
            text=True,
            env=full,
            timeout=60,
            check=False,
        )

    def ref(self, name: str) -> str:
        path = self.state / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []


@pytest.fixture
def box(tmp_path: Path) -> Box:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("git", GIT_STUB)):
        stub = bin_dir / name
        stub.write_bytes(body.encode("utf-8"))
        stub.chmod(0o755)
    state = tmp_path / "etc"
    log = tmp_path / "calls.log"
    env = dict(os.environ)
    env.update(
        {
            "TZ": "UTC",
            "RW_STATE_DIR": state.as_posix(),
            "STUB_BIN": bin_dir.as_posix(),
            "STUB_LOG": log.as_posix(),
            "STUB_HEAD": COMMIT_A,
            "STUB_REVISION": COMMIT_A,
        }
    )
    return Box(state=state, log=log, env=env)


def test_a_first_deploy_records_the_ref_and_no_previous(box: Box) -> None:
    result = box.run(REF_A)
    assert result.returncode == 0, result.stderr
    assert box.ref("image") == REF_A + "\n"
    assert box.ref("image.previous") == ""
    assert f"docker pull --quiet {REF_A}" in box.calls()
    smoke = f"docker run --rm --network none --memory 192m {REF_A} python -m refinery_watch.sources"
    assert f"{smoke} --help" in box.calls()
    assert re.fullmatch(rf"\S+Z deploy {re.escape(REF_A)}\n", box.ref("deploy.log"))


def test_a_second_deploy_keeps_the_first_as_previous(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run(REF_B, STUB_HEAD=COMMIT_B, STUB_REVISION=COMMIT_B)
    assert result.returncode == 0, result.stderr
    assert box.ref("image") == REF_B + "\n"
    assert box.ref("image.previous") == REF_A + "\n"


def test_redeploying_the_current_ref_changes_nothing(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run(REF_A)
    assert result.returncode == 0, result.stderr
    assert "already current" in result.stdout
    assert box.ref("image.previous") == ""


def test_rollback_swaps_current_and_previous(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    assert box.run(REF_B, STUB_HEAD=COMMIT_B, STUB_REVISION=COMMIT_B).returncode == 0
    result = box.run("--rollback")
    assert result.returncode == 0, result.stderr
    assert box.ref("image") == REF_A + "\n"
    assert box.ref("image.previous") == REF_B + "\n"
    pulls = [c for c in box.calls() if c.startswith("docker pull")]
    assert pulls[-1] == f"docker pull --quiet {REF_A}"
    assert box.ref("deploy.log").splitlines()[-1].endswith(f" rollback {REF_A}")


def test_rollback_needs_the_previous_commit_checked_out(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    assert box.run(REF_B, STUB_HEAD=COMMIT_B, STUB_REVISION=COMMIT_B).returncode == 0
    result = box.run("--rollback", STUB_HEAD=COMMIT_B, STUB_REVISION=COMMIT_A)
    assert result.returncode == 1
    assert "Check out the release tag first" in result.stderr
    assert box.ref("image") == REF_B + "\n"


def test_rollback_without_a_previous_ref_stops(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run("--rollback")
    assert result.returncode == 1
    assert "no previous image" in result.stderr
    assert box.ref("image") == REF_A + "\n"


@pytest.mark.parametrize(
    "arg",
    [
        "ghcr.io/owner/refinery-watch:v1.2.3",
        "sha256:" + "1" * 64,
        "docker.io/owner/refinery-watch@sha256:" + "1" * 64,
        "ghcr.io/owner/refinery-watch@sha256:" + "1" * 63,
        "ghcr.io/Owner/refinery-watch@sha256:" + "1" * 64,
    ],
)
def test_anything_but_a_ghcr_digest_ref_is_refused(box: Box, arg: str) -> None:
    result = box.run(arg)
    assert result.returncode == 1
    assert "Tags are refused" in result.stderr
    assert box.calls() == []
    assert not box.state.exists()


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"STUB_PULL_FAIL": "1"}, "pull failed"),
        ({"STUB_REPO_DIGEST": REF_B}, "does not carry digest"),
        ({"STUB_PLATFORM": "linux/arm64"}, "not linux/amd64"),
        ({"STUB_REVISION": ""}, "no org.opencontainers.image.revision label"),
        ({"STUB_REVISION": COMMIT_B}, "Check out the release tag first"),
        ({"STUB_RUN_FAIL": "1"}, "failed to start"),
        ({"TZ": "XST-4"}, "not UTC"),
    ],
)
def test_a_failed_check_leaves_the_current_ref_alone(
    box: Box, env: dict[str, str], message: str
) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run(REF_B, STUB_HEAD=COMMIT_B, STUB_REVISION=COMMIT_B, **env)
    assert result.returncode == 1
    assert message in result.stderr
    assert box.ref("image") == REF_A + "\n"
    assert box.ref("image.previous") == ""


def test_a_corrupt_state_file_stops_the_deploy(box: Box) -> None:
    box.state.mkdir()
    (box.state / "image").write_text("latest\n", encoding="utf-8")
    result = box.run(REF_A)
    assert result.returncode == 1
    assert "does not hold an image digest ref" in result.stderr
    assert box.calls() == []


def test_status_prints_both_refs(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run("--status")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"current:  {REF_A}", "previous: none"]


@pytest.mark.parametrize("args", [(), ("--force",), (REF_A, REF_B)])
def test_bad_usage_exits_2(box: Box, args: tuple[str, ...]) -> None:
    assert box.run(*args).returncode == 2


def test_the_script_never_connects_to_another_host() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert not re.search(r"\b(ssh|scp|rsync|sftp|curl|wget)\b", text)
