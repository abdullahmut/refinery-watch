"""Checks the per-role crontabs in infra/cron offline: placement, times, locks and pings."""

import csv
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, get_args
from zoneinfo import ZoneInfo

import pytest

from refinery_watch.flare.__main__ import _parser as flare_parser
from refinery_watch.sources.__main__ import SourceName
from refinery_watch.sources.store import robots_cleared

ROOT: Final = Path(__file__).resolve().parents[2]
CRON_DIR: Final = ROOT / "infra" / "cron"
OPS: Final = ROOT / "infra" / "ops"
ROLES: Final = ("ingest", "app", "data")
MEMORY: Final = {"ingest": "192m", "app": "256m"}
HEADER: Final = {
    "SHELL": "/bin/bash",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "MAILTO": '""',
    "OPS": "/opt/refinery-watch/infra/ops",
}
ASSIGN: Final = re.compile(r"^([A-Z_]+)=(.*)$")
# Sources left off the schedule until their robots status is cleared in data/sources.csv.
NOT_SCHEDULED: Final = frozenset({"gdelt_doc"})


@dataclass(frozen=True)
class Line:
    minutes: frozenset[int]
    hours: frozenset[int]
    rest: tuple[str, str, str]
    user: str
    job: str
    lock: str
    hc: str
    wait: int
    timeout: int
    command: tuple[str, ...]


def expand(field: str, top: int) -> frozenset[int]:
    out: set[int] = set()
    for part in field.split(","):
        body, _, step = part.partition("/")
        if body == "*":
            lo, hi = 0, top
        elif "-" in body:
            a, b = body.split("-")
            lo, hi = int(a), int(b)
        else:
            lo = hi = int(body)
        out.update(range(lo, hi + 1, int(step or 1)))
    return frozenset(out)


def text(role: str) -> str:
    return (CRON_DIR / f"{role}.cron").read_text(encoding="utf-8")


def header(role: str) -> dict[str, str]:
    found = {}
    for raw in text(role).splitlines():
        m = ASSIGN.match(raw)
        if m:
            found[m.group(1)] = m.group(2)
    return found


def lines(role: str) -> list[Line]:
    out = []
    for raw in text(role).splitlines():
        if not raw or raw.startswith("#") or ASSIGN.match(raw):
            continue
        fields = raw.split(None, 6)
        assert len(fields) == 7, raw
        minute, hour, dom, month, dow, user, cmd = fields
        words = shlex.split(cmd)
        assert words[0] == "$OPS/job.sh", raw
        args = words[1 : words.index("--")]
        opts = dict(zip(args[:-1:2], args[1:-1:2], strict=True))
        out.append(
            Line(
                expand(minute, 59),
                expand(hour, 23),
                (dom, month, dow),
                user,
                args[-1],
                opts["--lock"],
                opts["--hc"],
                int(opts["--wait"]),
                int(opts["--timeout"]),
                tuple(words[words.index("--") + 1 :]),
            )
        )
    return out


@pytest.mark.parametrize("role", ROLES)
def test_file_has_the_header_and_ends_with_a_newline(role: str) -> None:
    raw = (CRON_DIR / f"{role}.cron").read_bytes()
    assert raw.endswith(b"\n")
    assert b"\r" not in raw
    assert header(role) == HEADER
    assert "CRON_TZ" not in text(role)


@pytest.mark.parametrize("role", ROLES)
def test_every_line_runs_as_deploy_through_the_wrapper_every_day(role: str) -> None:
    jobs = lines(role)
    assert jobs
    for line in jobs:
        assert line.user == "deploy"
        assert line.rest == ("*", "*", "*")


@pytest.mark.parametrize("role", ROLES)
def test_every_ping_key_is_in_env_example(role: str) -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    for line in lines(role):
        assert f"HC_URL_{line.hc}=" in example


def test_ingest_runs_the_cleared_fetches_and_the_flare_fetch_under_one_lock() -> None:
    jobs = lines("ingest")
    assert {j.lock for j in jobs} == {"ingest"}
    fetches = [j for j in jobs if j.hc == "FETCH"]
    sources = {j.command[-1] for j in fetches}
    assert sources == set(get_args(SourceName)) - NOT_SCHEDULED
    for j in fetches:
        assert j.command[:2] == ("$OPS/in-image.sh", "192m")
        assert j.command[2:5] == ("python", "-m", "refinery_watch.sources")
        assert j.job == f"fetch_{j.command[-1]}"
    flare = [j for j in jobs if j.hc == "FLARE"]
    assert len(flare) == 1
    assert flare[0].command == (
        "$OPS/in-image.sh",
        "192m",
        "python",
        "-m",
        "refinery_watch.flare",
        "fetch",
    )
    assert flare_parser().parse_args(list(flare[0].command[5:])).command == "fetch"


def test_a_source_is_off_the_schedule_only_while_it_is_not_cleared() -> None:
    with (ROOT / "data" / "sources.csv").open(encoding="utf-8", newline="") as f:
        status = {row["source_id"]: row["robots_status"] for row in csv.DictReader(f)}
    for source in NOT_SCHEDULED:
        assert not robots_cleared(status[source]), f"{source} is cleared: add it to ingest.cron"
    for source in set(get_args(SourceName)) - NOT_SCHEDULED:
        assert robots_cleared(status[source]), f"{source} is scheduled but not cleared"


def test_app_runs_extraction_and_the_note_with_their_own_locks() -> None:
    jobs = lines("app")
    assert {j.job: j.lock for j in jobs} == {"extract": "extract", "note": "note"}
    for j in jobs:
        assert j.command[:2] == ("$OPS/in-image.sh", "256m")
    extract = [j for j in jobs if j.job == "extract"]
    assert len(extract) == 1
    assert extract[0].command[2:] == ("python", "-m", "refinery_watch.extract", "run")
    notes = [j for j in jobs if j.job == "note"]
    assert {(h, m) for j in notes for h in j.hours for m in j.minutes} == {(2, 0), (2, 20), (3, 0)}
    for j in notes:
        assert j.command[2:] == ("python", "-m", "refinery_watch.note", "send")


def test_the_note_at_0200_utc_is_0600_in_dubai() -> None:
    first = datetime(2026, 6, 1, 2, 0, tzinfo=UTC).astimezone(ZoneInfo("Asia/Dubai"))
    winter = datetime(2026, 12, 1, 2, 0, tzinfo=UTC).astimezone(ZoneInfo("Asia/Dubai"))
    assert (first.hour, first.minute) == (6, 0)
    assert (winter.hour, winter.minute) == (6, 0)


def test_data_runs_only_the_backup_at_0330() -> None:
    jobs = lines("data")
    assert len(jobs) == 1
    backup = jobs[0]
    assert (backup.job, backup.lock, backup.hc) == ("backup", "backup", "BACKUP")
    assert (backup.hours, backup.minutes) == (frozenset({3}), frozenset({30}))
    assert backup.command == ("$OPS/backup.sh",)


@pytest.mark.parametrize("role", ["ingest", "app"])
def test_fetch_and_extraction_never_start_in_hour_01(role: str) -> None:
    for line in lines(role):
        if line.job != "note":
            assert 1 not in line.hours, line.job


@pytest.mark.parametrize("role", ROLES)
def test_no_two_lines_on_one_lock_start_in_the_same_minute(role: str) -> None:
    seen: dict[tuple[str, int, int], str] = {}
    for line in lines(role):
        for h in line.hours:
            for m in line.minutes:
                slot = (line.lock, h, m)
                assert slot not in seen, (line.job, seen.get(slot))
                seen[slot] = line.job


@pytest.mark.parametrize("role", ROLES)
def test_every_script_named_exists_and_is_executable_in_git(role: str) -> None:
    names = {"job.sh"}
    for line in lines(role):
        names.update(w.removeprefix("$OPS/") for w in line.command if w.startswith("$OPS/"))
    git = shutil.which("git")
    for name in names:
        assert (OPS / name).is_file(), name
        if git is None:
            continue
        staged = subprocess.run(  # noqa: S603
            [git, "ls-files", "--stage", f"infra/ops/{name}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        if staged:
            assert staged.startswith("100755"), name


def test_install_script_refuses_an_unknown_role() -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not found")
    result = subprocess.run(  # noqa: S603
        [bash, (OPS / "install-cron.sh").as_posix(), "web"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 2
    assert "usage: install-cron.sh ingest|app|data" in result.stderr


KILL_AFTER_S: Final = 60


@pytest.mark.parametrize("role", ROLES)
def test_every_line_has_a_wait_and_a_time_limit(role: str) -> None:
    for line in lines(role):
        assert line.wait > 0, line.job
        assert line.timeout > 0, line.job


def test_the_note_ends_before_its_next_retry() -> None:
    for line in lines("app"):
        if line.job == "note":
            assert line.timeout + KILL_AFTER_S < 20 * 60
            assert line.wait <= 20 * 60


@pytest.mark.parametrize("role", ["ingest", "app"])
def test_a_lock_wait_never_pushes_a_start_into_the_next_hour(role: str) -> None:
    for line in lines(role):
        if line.job == "note":
            continue
        for minute in line.minutes:
            assert minute * 60 + line.wait < 3600, line.job


def test_the_backup_finishes_long_before_the_next_day() -> None:
    backup = lines("data")[0]
    assert backup.wait + backup.timeout + KILL_AFTER_S < 4 * 3600


def test_job_sh_wraps_the_command_in_timeout_with_kill_after() -> None:
    text = (OPS / "job.sh").read_text(encoding="utf-8")
    assert 'run=(timeout --kill-after=60 "$limit" "$@")' in text


def test_logs_are_not_world_readable() -> None:
    job = (OPS / "job.sh").read_text(encoding="utf-8").splitlines()
    assert job[job.index("set -euo pipefail") + 1] == "umask 027"
    install = (OPS / "install-cron.sh").read_text(encoding="utf-8")
    assert "install -d -m 0750 -o deploy -g deploy /var/log/refinery-watch" in install
    rotate = (OPS / "logrotate.conf").read_text(encoding="utf-8")
    assert "create 0640 deploy deploy" in rotate
