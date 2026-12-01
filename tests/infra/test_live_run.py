import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "live-run.sh"
BASH = shutil.which("bash")
SECRET = "s3cr3t-value-xyz"  # noqa: S105


def full_env(tmp_path: Path, **over: str) -> Path:
    refineries = tmp_path / "refineries.csv"
    refineries.write_text("refinery_id\n", encoding="utf-8")
    values = {
        "POSTGRES_PASSWORD": SECRET,
        "PG_HOST": "127.0.0.1",
        "PG_OWNER_PASSWORD": SECRET,
        "PG_APP_PASSWORD": SECRET,
        "CONTACT_EMAIL": "ops@example.test",
        "EIA_API_KEY": SECRET,
        "REFINERIES_CSV_PATH": refineries.as_posix(),
        "OBJECT_STORE_ENDPOINT": "https://store.example.test",
        "OBJECT_STORE_REGION": "auto",
        "OBJECT_STORE_BUCKET_RAW": "raw-bucket",
        "OBJECT_STORE_ACCESS_KEY": SECRET,
        "OBJECT_STORE_SECRET_KEY": SECRET,
        "ANTHROPIC_API_KEY": SECRET,
        "RESEND_API_KEY": SECRET,
        "NOTE_RECIPIENTS": "desk@example.test",
        "NOTE_FROM": '"Notes <notes@example.test>"',
    }
    values.update(over)
    path = tmp_path / "env"
    lines = ["# comment", ""] + [f"{k}={v}" for k, v in values.items() if v != "-"]
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def check(env_file: Path) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG_", "OBJECT_STORE"))}
    env["ENV_FILE"] = env_file.as_posix()
    return subprocess.run(  # noqa: S603
        [BASH, SCRIPT.as_posix(), "--check"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


pytestmark = pytest.mark.skipif(BASH is None, reason="bash not found")


def test_a_full_env_file_passes_the_check_and_prints_no_value(tmp_path: Path) -> None:
    result = check(full_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "check passed" in result.stdout
    assert SECRET not in result.stdout + result.stderr


def test_missing_keys_are_named_without_values(tmp_path: Path) -> None:
    result = check(full_env(tmp_path, NOTE_FROM="-", OBJECT_STORE_REGION="-"))
    assert result.returncode == 2
    assert "OBJECT_STORE_REGION NOTE_FROM" in result.stderr
    assert "FAILED at step 'check required settings'" in result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_a_remote_database_host_is_refused(tmp_path: Path) -> None:
    result = check(full_env(tmp_path, PG_HOST="10.0.0.5"))
    assert result.returncode == 2
    assert "PG_HOST must be 127.0.0.1" in result.stderr


def test_an_unquoted_hash_is_named_by_key_and_never_shows_the_value(tmp_path: Path) -> None:
    result = check(
        full_env(
            tmp_path,
            EIA_API_KEY=f"{SECRET} #tail-{SECRET}",
            RESEND_API_KEY=f'"{SECRET} #quoted"',
        )
    )
    assert result.returncode == 0, result.stderr
    assert (
        "WARN: EIA_API_KEY has an unquoted ' #'; everything after it is read as a comment."
        " Quote the value." in result.stderr
    )
    assert "RESEND_API_KEY" not in result.stderr
    assert "WARN" not in result.stdout
    assert SECRET not in result.stdout + result.stderr
    assert "tail-" not in result.stdout + result.stderr


def test_a_later_clean_line_clears_the_warning(tmp_path: Path) -> None:
    path = full_env(tmp_path, EIA_API_KEY="a #x")
    with path.open("ab") as f:
        f.write(b"EIA_API_KEY=b\n")
    result = check(path)
    assert result.returncode == 0, result.stderr
    assert "WARN" not in result.stdout + result.stderr


def test_a_later_cut_line_still_warns(tmp_path: Path) -> None:
    path = full_env(tmp_path)
    with path.open("ab") as f:
        f.write(b"EIA_API_KEY=b #x\n")
    result = check(path)
    assert "WARN: EIA_API_KEY has an unquoted ' #'" in result.stderr


def test_no_warning_without_an_unquoted_hash(tmp_path: Path) -> None:
    result = check(full_env(tmp_path))
    assert "WARN" not in result.stdout + result.stderr


def test_a_missing_env_file_names_the_first_step(tmp_path: Path) -> None:
    result = check(tmp_path / "absent")
    assert result.returncode == 2
    assert "not found" in result.stderr
    assert "FAILED at step 'load and check" in result.stderr


STUB = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
if [ -n "${STUB_FAIL:-}" ] && [[ "$*" == *"$STUB_FAIL"* ]]; then exit "${STUB_FAIL_CODE:-7}"; fi
exit 0
"""


def fake_repo(tmp_path: Path, **over: str) -> tuple[Path, Path, dict[str, str]]:
    """A copy of the script in an empty repo, with make, uv and docker stubbed on PATH."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "live-run.sh")
    shutil.copy(full_env(tmp_path, **over), repo / ".env")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("make", "uv", "docker"):
        stub = bin_dir / name
        stub.write_bytes(STUB.encode("utf-8"))
        stub.chmod(0o755)
    log = tmp_path / "calls.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG_", "OBJECT_STORE"))}
    for name in ("ENV_FILE", "FIRMS_MAP_KEY", "REFINERY_LOCATIONS_CSV_PATH"):
        env.pop(name, None)
    env["STUB_LOG"] = log.as_posix()
    env["STUB_BIN"] = bin_dir.as_posix()
    return repo, log, env


def run_full(repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    script = (repo / "scripts" / "live-run.sh").as_posix()
    prefix = 'PATH="$(cygpath -u "$STUB_BIN" 2>/dev/null || printf %s "$STUB_BIN"):$PATH"'
    return subprocess.run(  # noqa: S603
        [BASH, "-c", f'{prefix} bash "{script}"'],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def made(log: Path) -> list[str]:
    return [
        c.split("refinery_watch.", 1)[1].replace(".", " ", 1)
        for c in calls(log)
        if c.startswith("uv ")
    ]


def test_every_step_runs_in_order_when_all_pass(tmp_path: Path) -> None:
    repo, log, env = fake_repo(tmp_path)
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert made(log) == [
        "db migrate",
        "db seed sources",
        "db seed refineries",
        "sources hp_news",
        "sources hp_refining",
        "sources eia_wpsr",
        "extract run",
        "note send",
    ]
    assert "make up" in calls(log)
    assert SECRET not in result.stdout + result.stderr


def test_a_failing_step_is_named_and_nothing_after_it_runs(tmp_path: Path) -> None:
    repo, log, env = fake_repo(tmp_path)
    env["STUB_FAIL"] = "seed refineries"
    result = run_full(repo, env)
    assert result.returncode == 7
    assert "FAILED at step 'seed refineries' (exit 7)" in result.stderr
    text = "\n".join(calls(log))
    assert "seed refineries" in text
    assert "hp_news" not in text
    assert "note send" not in text


def test_a_full_run_refuses_another_env_file(tmp_path: Path) -> None:
    repo, log, env = fake_repo(tmp_path)
    env["ENV_FILE"] = (repo / ".env").as_posix()
    result = run_full(repo, env)
    assert result.returncode == 2
    assert "FAILED at step 'check this is a full run on .env'" in result.stderr
    assert "make up" not in calls(log)


def test_inline_comments_export_and_protected_keys(tmp_path: Path) -> None:
    path = full_env(tmp_path, CONTACT_EMAIL="ops@example.test # ops desk")
    with path.open("ab") as f:
        f.write(b"PATH=/nowhere\nexport NOTE_FROM=Notes <notes@example.test>\n")
        f.write(b'NOTE_RECIPIENTS="desk@example.test" # desk\n')
    show = tmp_path / "show.sh"
    show.write_bytes(
        (
            f'eval "$(sed -n \'/^PROTECTED=/p;/^load_env()/,/^}}/p\' "{SCRIPT.as_posix()}")"\n'
            'ENV_FILE="$1"; load_env\n'
            'printf "%s|%s|%s|%s" "$CONTACT_EMAIL" "$NOTE_FROM" "$PATH" "$NOTE_RECIPIENTS"\n'
        ).encode()
    )
    assert BASH is not None
    out = subprocess.run(  # noqa: S603
        [BASH, show.as_posix(), path.as_posix()],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    email, sender, path_value, recipients = out.stdout.split("|")
    assert recipients == "desk@example.test"
    assert email == "ops@example.test"
    assert sender == "Notes <notes@example.test>"
    assert path_value != "/nowhere"
    assert "PATH in" in out.stderr


FIRMS_KEY = "f1rmsk3yvalue0123456789abc"


def locations(tmp_path: Path) -> str:
    path = tmp_path / "locations.csv"
    path.write_text("refinery_id,lat,lon,radius_m,osm_ref,source_url,verified\n", encoding="utf-8")
    return path.as_posix()


@pytest.mark.parametrize("value", ["-", ""])
def test_without_a_firms_key_the_flare_fetch_is_skipped_and_the_run_goes_on(
    tmp_path: Path, value: str
) -> None:
    repo, log, env = fake_repo(
        tmp_path, FIRMS_MAP_KEY=value, REFINERY_LOCATIONS_CSV_PATH=locations(tmp_path)
    )
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert "skip: FIRMS_MAP_KEY is not set, flare fetch skipped" in result.stdout
    assert not any(c.startswith("flare") for c in made(log))
    assert made(log)[-2:] == ["extract run", "note send"]


def test_with_a_firms_key_circles_then_fetch_run_after_eia(tmp_path: Path) -> None:
    repo, log, env = fake_repo(
        tmp_path, FIRMS_MAP_KEY=FIRMS_KEY, REFINERY_LOCATIONS_CSV_PATH=locations(tmp_path)
    )
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert made(log)[5:] == [
        "sources eia_wpsr",
        "flare footprints --circles",
        "flare fetch",
        "extract run",
        "note send",
    ]
    assert "skip:" not in result.stdout
    assert FIRMS_KEY not in result.stdout + result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_a_failed_flare_fetch_warns_and_the_note_still_runs(tmp_path: Path) -> None:
    repo, log, env = fake_repo(
        tmp_path, FIRMS_MAP_KEY=FIRMS_KEY, REFINERY_LOCATIONS_CSV_PATH=locations(tmp_path)
    )
    env["STUB_FAIL"] = "flare fetch"
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert "WARN: flare fetch failed (exit 7)" in result.stderr
    assert made(log)[-2:] == ["extract run", "note send"]
    assert FIRMS_KEY not in result.stdout + result.stderr


def test_a_firms_key_without_a_locations_file_skips_the_flare_fetch(tmp_path: Path) -> None:
    repo, log, env = fake_repo(tmp_path, FIRMS_MAP_KEY=FIRMS_KEY)
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert "skip: REFINERY_LOCATIONS_CSV_PATH is not a file" in result.stdout
    assert not any(c.startswith("flare") for c in made(log))


def test_the_firms_key_is_not_required_by_the_check(tmp_path: Path) -> None:
    result = check(full_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "FIRMS_MAP_KEY" not in result.stderr


def test_a_failed_circles_step_warns_and_the_fetch_still_runs(tmp_path: Path) -> None:
    repo, log, env = fake_repo(
        tmp_path, FIRMS_MAP_KEY=FIRMS_KEY, REFINERY_LOCATIONS_CSV_PATH=locations(tmp_path)
    )
    env["STUB_FAIL"] = "footprints --circles"
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert "WARN: flare circles failed (exit 7)" in result.stderr
    assert "WARN: flare fetch failed" not in result.stderr
    assert made(log)[6:] == [
        "flare footprints --circles",
        "flare fetch",
        "extract run",
        "note send",
    ]
    assert FIRMS_KEY not in result.stdout + result.stderr


def test_a_note_already_running_is_not_a_failed_run(tmp_path: Path) -> None:
    repo, log, env = fake_repo(tmp_path)
    env["STUB_FAIL"] = "note send"
    env["STUB_FAIL_CODE"] = "75"
    result = run_full(repo, env)
    assert result.returncode == 0, result.stderr
    assert "another note run is in progress; this run sent nothing" in result.stdout
    assert "FAILED" not in result.stderr
    assert any("note send" in c for c in calls(log))


def test_a_failed_note_send_still_fails_the_run(tmp_path: Path) -> None:
    repo, log, env = fake_repo(tmp_path)
    env["STUB_FAIL"] = "note send"
    result = run_full(repo, env)
    assert result.returncode == 7
    assert "FAILED at step 'build and send the note' (exit 7)" in result.stderr
    assert any("note send" in c for c in calls(log))
