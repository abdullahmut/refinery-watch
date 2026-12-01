"""Runs infra/ops/job.sh with curl and flock stubbed on PATH. No network."""

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2]
JOB: Final = ROOT / "infra" / "ops" / "job.sh"
IN_IMAGE: Final = ROOT / "infra" / "ops" / "in-image.sh"
BASH: Final = shutil.which("bash")
HC_URL: Final = "https://hc-ping.example.test/ping/0f1e2d3c-token-4b5a"
SECRET: Final = "s3cr3t-value-xyz"  # noqa: S105
DIGEST: Final = "ghcr.io/owner/refinery-watch@sha256:" + "a" * 64

CURL_STUB: Final = """#!/usr/bin/env bash
cfg="$(cat)"
printf '%s\\n' "$cfg" >> "$STUB_DIR/curl.cfg"
printf 'curl %s\\n' "$*" >> "$STUB_DIR/calls.log"
exit "${STUB_CURL_EXIT:-0}"
"""
FLOCK_FREE: Final = "#!/usr/bin/env bash\nexit 0\n"
FLOCK_BUSY: Final = "#!/usr/bin/env bash\nexit 1\n"
DOCKER_STUB: Final = """#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$STUB_DIR/calls.log"
if [ "$1" = inspect ]; then
  [ -n "${STUB_DOCKER_STATE:-}" ] || exit 1
  echo "$STUB_DOCKER_STATE"
fi
if [ "$1" = run ] && [ -n "${STUB_DOCKER_SLEEP:-}" ]; then
  trap 'exit 143' TERM
  sleep "$STUB_DOCKER_SLEEP" &
  wait
fi
"""

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not found")


def stub(bin_dir: Path, name: str, text: str) -> None:
    path = bin_dir / name
    path.write_bytes(text.encode("utf-8"))
    path.chmod(0o755)


def setup(tmp_path: Path, *, flock: str | None = FLOCK_FREE, **env_lines: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "curl", CURL_STUB)
    stub(bin_dir, "docker", DOCKER_STUB)
    if flock is not None:
        stub(bin_dir, "flock", flock)
    env_file = tmp_path / "env"
    lines = [f"{k}={v}" for k, v in {"EIA_API_KEY": SECRET, **env_lines}.items()]
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HC_URL_", "RW_"))}
    env.update(
        {
            "STUB_DIR": tmp_path.as_posix(),
            "STUB_BIN": bin_dir.as_posix(),
            "RW_ENV_FILE": env_file.as_posix(),
            "RW_LOG_DIR": (tmp_path / "log").as_posix(),
            "RW_LOCK_DIR": (tmp_path / "lock").as_posix(),
        }
    )
    return env


def command(env: dict[str, str], *args: str) -> list[str]:
    assert BASH is not None
    prefix = 'PATH="$(cygpath -u "$STUB_BIN" 2>/dev/null || printf %s "$STUB_BIN"):$PATH"'
    quoted = " ".join(f"'{a}'" for a in args)
    return [BASH, "-c", f'{prefix} bash "{JOB.as_posix()}" {quoted}']


def run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        command(env, *args), capture_output=True, text=True, env=env, timeout=60, check=False
    )


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def everything(tmp_path: Path, result: subprocess.CompletedProcess[str]) -> str:
    """All output a person could read: stdout, stderr, the job log and the stub's argv log."""
    return (
        result.stdout
        + result.stderr
        + read(tmp_path / "log" / "demo.log")
        + read(tmp_path / "calls.log")
    )


def pings(tmp_path: Path) -> list[str]:
    return [
        line.split('"')[1] for line in read(tmp_path / "curl.cfg").splitlines() if "url" in line
    ]


def test_success_pings_start_then_success_and_never_prints_the_url(tmp_path: Path) -> None:
    env = setup(tmp_path, HC_URL_DEMO=HC_URL)
    result = run(env, "demo", "--", "bash", "-c", "echo hello-from-job")
    assert result.returncode == 0, everything(tmp_path, result)
    sent = pings(tmp_path)
    assert len(sent) == 2
    assert sent[0].split("?")[0] == HC_URL + "/start"
    assert sent[1].split("?")[0] == HC_URL
    log = read(tmp_path / "log" / "demo.log")
    assert "hello-from-job" in log
    assert "start: bash -c echo hello-from-job" in log
    assert "end: exit=0" in log
    text = everything(tmp_path, result)
    assert HC_URL not in text
    assert "token" not in text
    assert SECRET not in text


def test_failure_pings_fail_with_the_exit_code(tmp_path: Path) -> None:
    env = setup(tmp_path, HC_URL_DEMO=HC_URL)
    result = run(env, "demo", "--", "bash", "-c", "exit 7")
    assert result.returncode == 7
    sent = pings(tmp_path)
    assert [s.split("?")[0] for s in sent] == [HC_URL + "/start", HC_URL + "/fail"]
    assert "--data-raw job=demo exit=7" in read(tmp_path / "calls.log")
    for call in read(tmp_path / "calls.log").splitlines():
        assert call.startswith("curl -q ")
    assert "end: exit=7" in read(tmp_path / "log" / "demo.log")
    assert HC_URL not in everything(tmp_path, result)


def test_an_unset_url_skips_the_ping_with_one_line(tmp_path: Path) -> None:
    env = setup(tmp_path)
    result = run(env, "demo", "--", "bash", "-c", "exit 0")
    assert result.returncode == 0
    assert read(tmp_path / "calls.log") == ""
    log = read(tmp_path / "log" / "demo.log")
    assert log.count("no ping") == 1
    assert "no ping: HC_URL_DEMO is not set" in log


def test_hc_key_picks_the_variable(tmp_path: Path) -> None:
    env = setup(tmp_path, HC_URL_FETCH=HC_URL)
    result = run(env, "--hc", "FETCH", "demo", "--", "bash", "-c", "exit 0")
    assert result.returncode == 0
    assert len(pings(tmp_path)) == 2


def test_a_url_that_is_not_https_is_not_used_or_printed(tmp_path: Path) -> None:
    plain = "http://hc.example.test/ping/plain-token"
    env = setup(tmp_path, HC_URL_DEMO=plain)
    result = run(env, "demo", "--", "bash", "-c", "exit 0")
    assert result.returncode == 0
    assert pings(tmp_path) == []
    assert "HC_URL_DEMO is not an https URL" in read(tmp_path / "log" / "demo.log")
    assert "plain-token" not in everything(tmp_path, result)


def test_a_failed_ping_does_not_fail_the_job(tmp_path: Path) -> None:
    env = setup(tmp_path, HC_URL_DEMO=HC_URL)
    env["STUB_CURL_EXIT"] = "6"
    result = run(env, "demo", "--", "bash", "-c", "exit 0")
    assert result.returncode == 0
    log = read(tmp_path / "log" / "demo.log")
    assert "ping /start failed: curl exit 6" in log
    assert HC_URL not in everything(tmp_path, result)


def test_the_command_sees_env_values_but_no_ping_url(tmp_path: Path) -> None:
    env = setup(tmp_path, HC_URL_DEMO=HC_URL, NOTE_FROM='"Notes <n@example.test>"')
    script = 'echo "from=$NOTE_FROM hc=${HC_URL_DEMO:-none} keys=$RW_ENV_KEYS"'
    result = run(env, "demo", "--", "bash", "-c", script)
    assert result.returncode == 0
    log = read(tmp_path / "log" / "demo.log")
    assert "from=Notes <n@example.test> hc=none keys=EIA_API_KEY NOTE_FROM" in log


def test_a_busy_lock_does_not_run_the_command_and_pings_fail(tmp_path: Path) -> None:
    env = setup(tmp_path, flock=FLOCK_BUSY, HC_URL_DEMO=HC_URL)
    result = run(env, "--wait", "0", "demo", "--", "bash", "-c", "echo ran")
    assert result.returncode == 75
    log = read(tmp_path / "log" / "demo.log")
    assert "not run: lock demo still busy after 0s" in log
    assert "start:" not in log
    assert [s.split("?")[0] for s in pings(tmp_path)] == [HC_URL + "/fail"]
    assert "exit=75" in read(tmp_path / "calls.log")


def test_a_missing_env_file_exits_2(tmp_path: Path) -> None:
    env = setup(tmp_path)
    env["RW_ENV_FILE"] = (tmp_path / "absent").as_posix()
    result = run(env, "demo", "--", "bash", "-c", "echo ran")
    assert result.returncode == 2
    assert "not run: env file missing" in read(tmp_path / "log" / "demo.log")


@pytest.mark.parametrize(
    "args",
    [
        ("demo",),
        ("demo", "bash"),
        ("Demo", "--", "true"),
        ("--lock", "a-b", "demo", "--", "true"),
        ("--wait", "x", "demo", "--", "true"),
        ("--bogus", "demo", "--", "true"),
    ],
)
def test_usage_errors_exit_2(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = run(setup(tmp_path), *args)
    assert result.returncode == 2
    assert "usage: job.sh" in result.stderr


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock not found")
def test_a_second_run_waits_on_the_real_lock(tmp_path: Path) -> None:
    env = setup(tmp_path, flock=None)
    marker = (tmp_path / "started").as_posix()
    first = subprocess.Popen(  # noqa: S603
        command(env, "--lock", "shared", "demo", "--", "bash", "-c", f"touch {marker}; sleep 4"),
        env=env,
    )
    try:
        deadline = time.monotonic() + 20
        while not Path(marker).exists():
            assert time.monotonic() < deadline, "first job never started"
            time.sleep(0.1)
        second = run(env, "--lock", "shared", "--wait", "0", "other", "--", "true")
        assert second.returncode == 75
        assert "lock shared still busy" in read(tmp_path / "log" / "other.log")
    finally:
        first.wait(timeout=30)
    assert first.returncode == 0
    third = run(env, "--lock", "shared", "--wait", "0", "other", "--", "true")
    assert third.returncode == 0


def run_in_image(
    tmp_path: Path, image: str, *args: str, state: str = ""
) -> subprocess.CompletedProcess[str]:
    env = setup(tmp_path)
    env["STUB_DOCKER_STATE"] = state
    image_file = tmp_path / "image"
    image_file.write_text(image + "\n", encoding="utf-8")
    env["RW_IMAGE_FILE"] = image_file.as_posix()
    env["RW_ENV_KEYS"] = "EIA_API_KEY HC_URL_DEMO NOTE_FROM"
    env["EIA_API_KEY"] = SECRET
    env["RW_JOB"] = "demo"
    assert BASH is not None
    prefix = 'PATH="$(cygpath -u "$STUB_BIN" 2>/dev/null || printf %s "$STUB_BIN"):$PATH"'
    quoted = " ".join(f"'{a}'" for a in args)
    return subprocess.run(  # noqa: S603
        [BASH, "-c", f'{prefix} bash "{IN_IMAGE.as_posix()}" {quoted}'],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_in_image_passes_keys_by_name_with_a_memory_limit(tmp_path: Path) -> None:
    result = run_in_image(tmp_path, DIGEST, "192m", "python", "-m", "refinery_watch.note", "send")
    assert result.returncode == 0, result.stderr
    calls = read(tmp_path / "calls.log").splitlines()
    assert calls == [
        "docker inspect --type container -f {{.State.Running}} refinery-watch-demo",
        "docker run --rm --name refinery-watch-demo --memory 192m --memory-swap 192m"
        " --security-opt no-new-privileges:true -e EIA_API_KEY -e NOTE_FROM "
        f"{DIGEST} python -m refinery_watch.note send",
    ]
    assert SECRET not in "\n".join(calls)


@pytest.mark.parametrize("image", ["ghcr.io/owner/refinery-watch:v1.0.0", "", "a b@sha256:00"])
def test_in_image_refuses_an_image_not_pinned_by_digest(tmp_path: Path, image: str) -> None:
    result = run_in_image(tmp_path, image, "192m", "python")
    assert result.returncode == 2
    assert "pinned by digest" in result.stderr
    assert read(tmp_path / "calls.log") == ""


TIMEOUT: Final = shutil.which("timeout")


@pytest.mark.skipif(TIMEOUT is None, reason="timeout not found")
def test_a_job_over_its_time_limit_is_stopped_and_pings_fail(tmp_path: Path) -> None:
    env = setup(tmp_path, HC_URL_DEMO=HC_URL)
    started = time.monotonic()
    result = run(env, "--timeout", "1", "demo", "--", "sleep", "20")
    assert time.monotonic() - started < 15
    assert result.returncode == 124
    log = read(tmp_path / "log" / "demo.log")
    assert "end: exit=124" in log
    assert "stopped: over the 1s limit" in log
    assert "--data-raw job=demo exit=124" in read(tmp_path / "calls.log")


@pytest.mark.skipif(TIMEOUT is None, reason="timeout not found")
def test_the_time_limit_also_stops_the_container(tmp_path: Path) -> None:
    env = setup(tmp_path)
    image_file = tmp_path / "image"
    image_file.write_text(DIGEST + "\n", encoding="utf-8")
    env["RW_IMAGE_FILE"] = image_file.as_posix()
    env["STUB_DOCKER_SLEEP"] = "20"
    script = IN_IMAGE.as_posix()
    result = run(env, "--timeout", "1", "demo", "--", "bash", script, "192m", "python")
    assert result.returncode == 124
    assert "docker stop -t 30 refinery-watch-demo" in read(tmp_path / "calls.log")


@pytest.mark.skipif(os.name == "nt", reason="file modes need a POSIX file system")
def test_the_job_log_is_not_world_readable(tmp_path: Path) -> None:
    env = setup(tmp_path)
    assert run(env, "demo", "--", "true").returncode == 0
    assert (tmp_path / "log" / "demo.log").stat().st_mode & 0o007 == 0


DROPPED: Final = {
    "TZ": "Asia/Dubai",
    "HTTPS_PROXY": "http://proxy.example.test:3128",
    "CURL_HOME": "/srv/curl-home",
    "DOCKER_HOST": "tcp://other.example.test:2375",
    "BACKUP_STAMP": "20260101T000000Z",
    "BASH_FUNC_X": "y",
    "POSIXLY_CORRECT": "1",
    "TMPDIR": "/srv/elsewhere",
    "SSL_CERT_FILE": "/srv/ca.pem",
    "RW_LOCK_DIR": "/nowhere",
    "XDG_CONFIG_HOME": "/srv/config",
    "OPENSSL_CONF": "/srv/openssl.cnf",
    "SSLKEYLOGFILE": "/srv/keys.log",
}


def test_env_file_keys_that_steer_the_tools_are_dropped_by_name(tmp_path: Path) -> None:
    env = setup(tmp_path, **DROPPED)
    script = 'echo "proxy=${HTTPS_PROXY:-unset} keys=$RW_ENV_KEYS"'
    result = run(env, "demo", "--", "bash", "-c", script)
    assert result.returncode == 0
    log = read(tmp_path / "log" / "demo.log")
    for name in DROPPED:
        assert f"env: {name} in " in log
    assert "proxy=unset keys=EIA_API_KEY\n" in log
    for value in DROPPED.values():
        if len(value) > 3:
            assert value not in log


def test_malformed_lines_are_given_by_number_without_the_value(tmp_path: Path) -> None:
    env = setup(tmp_path)
    with Path(env["RW_ENV_FILE"]).open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"lower_key={SECRET}\n{SECRET}\nGOOD = {SECRET}\nDOLLAR=a$b{SECRET}\n")
    result = run(env, "demo", "--", "true")
    assert result.returncode == 0
    log = read(tmp_path / "log" / "demo.log")
    assert "env: line 2 of" in log
    assert "env: line 3 of" in log
    assert "env: line 4 of" in log
    assert "env: DOLLAR in" in log
    assert "holds $ or \\" in log
    assert SECRET not in log


def test_in_image_refuses_while_the_container_is_still_running(tmp_path: Path) -> None:
    result = run_in_image(tmp_path, DIGEST, "192m", "python", state="true")
    assert result.returncode == 75
    assert "container refinery-watch-demo is still running" in result.stderr
    calls = read(tmp_path / "calls.log").splitlines()
    assert calls == ["docker inspect --type container -f {{.State.Running}} refinery-watch-demo"]


def test_in_image_removes_an_exited_container_first(tmp_path: Path) -> None:
    result = run_in_image(tmp_path, DIGEST, "192m", "python", state="false")
    assert result.returncode == 0, result.stderr
    calls = read(tmp_path / "calls.log").splitlines()
    assert calls[:2] == [
        "docker inspect --type container -f {{.State.Running}} refinery-watch-demo",
        "docker rm refinery-watch-demo",
    ]
    assert calls[2].startswith("docker run --rm --name refinery-watch-demo ")
