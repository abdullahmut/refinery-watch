"""Runs scripts/deploy.sh with docker, git, gh and flock stubbed on PATH. No network."""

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
case "$*" in
  *"rev-parse HEAD"*) echo "$STUB_HEAD" ;;
  *"remote get-url origin"*) [ -n "$STUB_ORIGIN" ] || exit 2; echo "$STUB_ORIGIN" ;;
esac
exit 0
"""

GH_STUB: Final[str] = """#!/usr/bin/env bash
echo "gh $*" >> "$STUB_LOG"
[ -z "${STUB_GH_FAIL:-}" ] || exit 1
exit 0
"""

FLOCK_STUB: Final[str] = """#!/usr/bin/env bash
echo "flock $*" >> "$STUB_LOG"
exit "${STUB_FLOCK_RC:-0}"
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
    stubs = (("docker", DOCKER_STUB), ("git", GIT_STUB), ("gh", GH_STUB), ("flock", FLOCK_STUB))
    for name, body in stubs:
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
            "STUB_ORIGIN": "https://github.com/Owner/refinery-watch.git",
            "RW_GH": "gh",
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
        "ghcr.io/other/refinery-watch@sha256:" + "1" * 64,
        "ghcr.io/owner/other@sha256:" + "1" * 64,
    ],
)
def test_anything_but_this_repos_digest_ref_is_refused(box: Box, arg: str) -> None:
    result = box.run(arg)
    assert result.returncode == 1
    assert "Other owners and tags are refused" in result.stderr
    assert not any(c.startswith("docker") for c in box.calls())
    assert not box.state.exists()


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"STUB_PULL_FAIL": "1"}, "pull failed"),
        ({"STUB_REPO_DIGEST": REF_A}, "does not carry digest"),
        ({"STUB_PLATFORM": "linux/arm64"}, "not linux/amd64"),
        ({"STUB_REVISION": ""}, "no org.opencontainers.image.revision label"),
        ({"STUB_REVISION": COMMIT_A}, "Check out the release tag first"),
        ({"STUB_RUN_FAIL": "1"}, "failed to start"),
        ({"TZ": "XST-4"}, "not UTC"),
    ],
)
def test_a_failed_check_leaves_the_current_ref_alone(
    box: Box, env: dict[str, str], message: str
) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run(REF_B, **{"STUB_HEAD": COMMIT_B, "STUB_REVISION": COMMIT_B, **env})
    assert result.returncode == 1
    assert message in result.stderr
    assert box.ref("image") == REF_A + "\n"
    assert box.ref("image.previous") == ""


def test_a_corrupt_state_file_stops_the_deploy(box: Box) -> None:
    box.state.mkdir()
    (box.state / "image").write_text("latest\n", encoding="utf-8")
    result = box.run(REF_A)
    assert result.returncode == 1
    assert "does not hold a ghcr.io/owner digest ref" in result.stderr
    assert not any(c.startswith("docker") for c in box.calls())


def test_status_prints_both_refs(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    result = box.run("--status")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"current:  {REF_A}", "previous: none"]


@pytest.mark.parametrize("args", [(), ("--force",), (REF_A, REF_B)])
def test_bad_usage_exits_2(box: Box, args: tuple[str, ...]) -> None:
    assert box.run(*args).returncode == 2


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/Owner/refinery-watch.git",
        "https://github.com/owner/refinery-watch",
        "git@github.com:OWNER/refinery-watch.git",
    ],
)
def test_the_owner_comes_from_the_origin_remote(box: Box, origin: str) -> None:
    result = box.run(REF_A, STUB_ORIGIN=origin)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "https://gitlab.com/owner/refinery-watch.git",
        "https://github.com/owner/other.git",
        "https://github.com/owner/refinery-watch.git.evil",
    ],
)
def test_an_unknown_origin_stops_before_any_pull(box: Box, origin: str) -> None:
    result = box.run(REF_A, STUB_ORIGIN=origin)
    assert result.returncode == 1
    assert not any(c.startswith("docker") for c in box.calls())


def test_every_git_call_disables_fsmonitor(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    git_calls = [c for c in box.calls() if c.startswith("git ")]
    assert len(git_calls) == 2
    assert all("-c core.fsmonitor=false" in c for c in git_calls)
    assert all("-c safe.directory=" in c for c in git_calls)


def test_attestation_is_checked_when_gh_is_present(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    assert f"gh attestation verify oci://{REF_A} --repo owner/refinery-watch" in box.calls()


def test_a_failed_attestation_stops_the_deploy(box: Box) -> None:
    result = box.run(REF_A, STUB_GH_FAIL="1")
    assert result.returncode == 1
    assert "attestation check failed" in result.stderr
    assert box.ref("image") == ""
    assert not any(c.startswith("docker run") for c in box.calls())


def test_without_gh_the_deploy_says_attestation_was_not_checked(box: Box) -> None:
    result = box.run(REF_A, RW_GH="gh-not-installed")
    assert result.returncode == 0, result.stderr
    assert "attestation was not checked on this box" in result.stdout
    assert not any(c.startswith("gh ") for c in box.calls())


@pytest.mark.parametrize("args", [(REF_A,), ("--rollback",)])
def test_a_held_lock_stops_before_any_pull(box: Box, args: tuple[str, ...]) -> None:
    result = box.run(*args, STUB_FLOCK_RC="1")
    assert result.returncode == 1
    assert "another deploy is running" in result.stderr
    assert "flock -n 9" in box.calls()
    assert not any(c.startswith("docker") for c in box.calls())


def test_no_temp_files_are_left_behind(box: Box) -> None:
    assert box.run(REF_A).returncode == 0
    assert box.run(REF_B, STUB_HEAD=COMMIT_B, STUB_REVISION=COMMIT_B).returncode == 0
    assert box.run("--rollback").returncode == 0
    names = {p.name for p in box.state.iterdir()}
    assert names == {"image", "image.previous", "deploy.log", ".lock"}


def body(name: str) -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    return text.split(f"\n{name}() {{\n", 1)[1].split("\n}\n", 1)[0]


def test_rollback_makes_the_good_ref_current_before_anything_else() -> None:
    lines = body("rollback").splitlines()
    log = lines.index('  log_history rollback "$previous"')
    current = lines.index('  write_ref "$CURRENT" "$previous"')
    previous = lines.index('  write_ref "$PREVIOUS" "$current"')
    assert log < current < previous


def test_deploy_logs_before_it_writes_and_keeps_the_old_ref_until_last() -> None:
    lines = body("deploy").splitlines()
    log = lines.index('  log_history deploy "$ref"')
    previous = lines.index('    write_ref "$PREVIOUS" "$current"')
    current = lines.index('  write_ref "$CURRENT" "$ref"')
    assert log < previous < current


def test_temp_files_come_from_mktemp_in_the_state_dir() -> None:
    assert 'tmp="$(mktemp "$STATE_DIR/.ref.XXXXXX")"' in body("write_ref")


def test_the_script_never_connects_to_another_host() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert not re.search(r"\b(ssh|scp|rsync|sftp|curl|wget)\b", text)
