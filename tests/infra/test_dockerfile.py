"""Checks the Dockerfile and .dockerignore as text. No docker binary."""

import re
from pathlib import Path
from typing import Final

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
DOCKERFILE: Final[str] = (ROOT / "Dockerfile").read_text(encoding="utf-8")
IGNORE: Final[list[str]] = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()


def instructions(name: str) -> list[str]:
    return [
        line.split(None, 1)[1]
        for line in DOCKERFILE.splitlines()
        if line.split(None, 1)[:1] == [name] and len(line.split(None, 1)) == 2
    ]


def test_every_base_image_is_pinned_by_digest() -> None:
    froms = instructions("FROM")
    assert len(froms) == 3
    pinned = re.compile(r"[a-z0-9./-]+:[0-9][0-9.]*[a-z0-9.-]*@sha256:[0-9a-f]{64}")
    for line in froms:
        image = line.split()[0]
        assert pinned.fullmatch(image), image


def test_runtime_is_python_3_12() -> None:
    assert instructions("FROM")[-1].startswith("python:3.12.")


def test_dependencies_come_from_the_lock_without_dev() -> None:
    runs = " ".join(instructions("RUN"))
    syncs = re.findall(r"uv sync[^\n&]*", runs)
    assert syncs
    assert all("--locked" in s and "--no-dev" in s for s in syncs)


def test_runs_as_a_non_root_user() -> None:
    users = instructions("USER")
    assert users
    assert users[-1] not in {"root", "0"}
    assert DOCKERFILE.rindex("USER ") > DOCKERFILE.rindex("COPY ")


def test_no_entrypoint_so_the_job_command_is_passed_whole() -> None:
    assert instructions("ENTRYPOINT") == []
    assert instructions("CMD") == ['["python", "-m", "refinery_watch.sources", "--help"]']


def test_notes_that_repo_root_is_wrong_inside_the_image() -> None:
    assert "REPO_ROOT (parents[3])" in DOCKERFILE
    assert "note/__main__.py" in DOCKERFILE
    assert "extract/golden.py" in DOCKERFILE


def test_build_context_is_an_allow_list() -> None:
    rules = [r for r in IGNORE if r and not r.startswith("#")]
    assert rules[0] == "*"
    allowed = {r[1:] for r in rules if r.startswith("!")}
    assert allowed == {
        "pyproject.toml",
        "uv.lock",
        "src/",
        "data/sources.csv",
        "data/unit_product_map.csv",
    }
