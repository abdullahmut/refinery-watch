import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "live-run.sh"
BASH = shutil.which("bash")
SECRET = "s3cr3t-value-xyz"  # noqa: S105
STEPS = [
    "make up",
    "migrate",
    "seed sources",
    "seed refineries",
    "fetch hp_news",
    "fetch hp_refining",
    "fetch eia_wpsr",
    "extract",
    "build and send the note",
]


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


def test_a_missing_env_file_names_the_first_step(tmp_path: Path) -> None:
    result = check(tmp_path / "absent")
    assert result.returncode == 2
    assert "not found" in result.stderr
    assert "FAILED at step 'load and check" in result.stderr


def test_the_steps_run_in_order_and_stop_on_error() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    positions = [text.index(f'step "{name}"') for name in STEPS]
    assert positions == sorted(positions)
