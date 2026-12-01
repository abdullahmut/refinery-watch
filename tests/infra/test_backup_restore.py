"""Runs infra/ops/backup.sh and restore.sh. The bucket is a local directory behind a curl stub.

The integration test dumps and restores real scratch databases with pg_dump and pg_restore inside
the Postgres container that publishes port 5432 (rw-ci-pg on the laptop, the service container in
CI), through docker exec. Real age is used when it is installed, a stub otherwise.
"""

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest

ROOT: Final = Path(__file__).resolve().parents[2]
BACKUP: Final = ROOT / "infra" / "ops" / "backup.sh"
RESTORE: Final = ROOT / "infra" / "ops" / "restore.sh"
BASH: Final = shutil.which("bash")
DOCKER: Final = shutil.which("docker")
SECRET: Final = "backup-secret-xyz"  # noqa: S105
ENDPOINT: Final = "https://store.example.test"
BUCKET: Final = "rw-backup-test"
STAMP: Final = "20261201T033000Z"
PSQL_ARGS: Final = ("-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d")

CURL_STUB: Final = """#!/usr/bin/env bash
cat >> "$STUB_DIR/curl.cfg"
printf 'curl %s\\n' "$*" >> "$STUB_DIR/calls.log"
up="" out="" url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -T) up="$2"; shift 2 ;;
    -o) out="$2"; shift 2 ;;
    -K|-X|--retry) shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
key="${url#"$STUB_PREFIX"}"
[ "$key" != "$url" ] || exit 6
mkdir -p "$STUB_DIR/store/$(dirname "$key")"
if [ -n "$up" ]; then
  cp "$up" "$STUB_DIR/store/$key"
else
  cp "$STUB_DIR/store/$key" "$out" || exit 22
fi
"""
AGE_STUB: Final = """#!/usr/bin/env bash
mode=enc out="" in=""
while [ $# -gt 0 ]; do
  case "$1" in
    -d) mode=dec; shift ;;
    -r|-i) shift 2 ;;
    -o) out="$2"; shift 2 ;;
    *) in="$1"; shift ;;
  esac
done
if [ "$mode" = enc ]; then
  { printf 'STUBAGE\\n'; cat "$in"; } > "$out"
else
  [ "$(head -n 1 "$in")" = STUBAGE ] || exit 1
  tail -n +2 "$in" > "$out"
fi
"""

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not found")


def stub(bin_dir: Path, name: str, text: str) -> None:
    path = bin_dir / name
    path.write_bytes(text.encode("utf-8"))
    path.chmod(0o755)


def base_env(tmp_path: Path, **over: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub(bin_dir, "curl", CURL_STUB)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PG_", "OBJECT_STORE", "BACKUP_", "HC_URL_"))
    }
    env.update(
        {
            "STUB_DIR": tmp_path.as_posix(),
            "STUB_BIN": bin_dir.as_posix(),
            "STUB_PREFIX": f"{ENDPOINT}/{BUCKET}/",
            "OBJECT_STORE_ENDPOINT": ENDPOINT,
            "OBJECT_STORE_REGION": "auto",
            "OBJECT_STORE_BUCKET_BACKUP": BUCKET,
            "OBJECT_STORE_BACKUP_ACCESS_KEY": "backup-access-id",
            "OBJECT_STORE_BACKUP_SECRET_KEY": SECRET,
            "BACKUP_AGE_RECIPIENT": "age1stubrecipient",
        }
    )
    env.update(over)
    return env


def run(script: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    prefix = 'PATH="$(cygpath -u "$STUB_BIN" 2>/dev/null || printf %s "$STUB_BIN"):$PATH"'
    quoted = " ".join(f"'{a}'" for a in args)
    return subprocess.run(  # noqa: S603
        [BASH, "-c", f'{prefix} bash "{script.as_posix()}" {quoted}'],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.mark.parametrize(
    ("target", "extra", "code", "message"),
    [
        ("refinery_watch", (), 3, "add --force-prod"),
        ("scratch", (), 3, "must start with restore_"),
        ("Restore-1", (), 2, "not a plain database name"),
        ("restore_x", ("--key", "daily/a.dump.age"), 2, "usage: restore.sh"),
    ],
)
def test_restore_refuses_before_touching_anything(
    tmp_path: Path, target: str, extra: tuple[str, ...], code: int, message: str
) -> None:
    env = base_env(tmp_path)
    args = ("--target", target, "--identity", "id", "--file", "x-20261201T033000Z.dump.age")
    result = run(RESTORE, env, *args, *extra)
    assert result.returncode == code, result.stderr
    assert message in result.stderr
    assert read(tmp_path / "calls.log") == ""


def test_restore_uses_pg_database_as_the_production_name(tmp_path: Path) -> None:
    env = base_env(tmp_path, PG_DATABASE="restore_prod")
    args = ("--target", "restore_prod", "--identity", "id", "--file", "a.dump.age")
    result = run(RESTORE, env, *args)
    assert result.returncode == 3
    assert "restore_prod is the production database" in result.stderr


def test_backup_names_missing_settings_and_prints_no_value(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    del env["OBJECT_STORE_BUCKET_BACKUP"]
    del env["BACKUP_AGE_RECIPIENT"]
    result = run(BACKUP, env)
    assert result.returncode == 2
    assert "set these: OBJECT_STORE_BUCKET_BACKUP BACKUP_AGE_RECIPIENT" in result.stderr
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("BACKUP_AGE_RECIPIENT", "ssh-ed25519 AAAA", "not an age public key"),
        ("OBJECT_STORE_ENDPOINT", "http://store.example.test", "must be https://host"),
        ("PG_DATABASE", "prod; drop", "not a plain database name"),
    ],
)
def test_backup_refuses_a_bad_setting(tmp_path: Path, key: str, value: str, message: str) -> None:
    result = run(BACKUP, base_env(tmp_path, **{key: value}))
    assert result.returncode == 2
    assert message in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--stamp", "2026-12-01"), "--stamp must look like 20261201T033000Z"),
        (("--stamp",), "usage: backup.sh"),
        (("--other",), "usage: backup.sh"),
    ],
)
def test_backup_takes_the_stamp_only_from_its_argument(
    tmp_path: Path, args: tuple[str, ...], message: str
) -> None:
    result = run(BACKUP, base_env(tmp_path, BACKUP_STAMP=STAMP), *args)
    assert result.returncode == 2
    assert message in result.stderr


def pg_container() -> str | None:
    """The running container that publishes Postgres on port 5432, if there is one."""
    if DOCKER is None:
        return None
    named = os.environ.get("RW_TEST_PG_CONTAINER")
    if named:
        return named
    found = subprocess.run(  # noqa: S603
        [DOCKER, "ps", "--filter", "publish=5432", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    names = found.stdout.split()
    return names[0] if found.returncode == 0 and names else None


def psql(container: str, db: str, sql: str) -> str:
    assert DOCKER is not None
    result = subprocess.run(  # noqa: S603
        [DOCKER, "exec", "-i", "-u", "postgres", container, "psql", *PSQL_ARGS, db],
        input=sql,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return result.stdout.replace("\r", "")


SEED: Final = """
CREATE TABLE public.thing (id int PRIMARY KEY, label text, seen_at timestamptz);
INSERT INTO public.thing VALUES
  (1, 'one', '2026-11-30T02:00:00Z'),
  (2, E'two\\nlines\\tand tab', '2026-11-30T03:00:00Z'),
  (3, NULL, NULL);
CREATE SCHEMA other;
CREATE TABLE other."Odd Name" (x int);
INSERT INTO other."Odd Name" VALUES (5), (6);
CREATE TABLE public.empty_table (x int);
"""
ROWS: Final = (
    "SELECT id, coalesce(label, '<null>'), coalesce(seen_at::text, '<null>')"
    " FROM public.thing ORDER BY id;"
    ' SELECT x FROM other."Odd Name" ORDER BY x;'
    " SELECT count(*) FROM public.empty_table;"
)


@pytest.fixture
def scratch_dbs() -> Iterator[tuple[str, str, str]]:
    container = pg_container()
    if container is None:
        pytest.skip("no Postgres container publishes port 5432")
    tag = uuid.uuid4().hex[:10]
    source, target = f"rw_backup_src_{tag}", f"restore_rw_test_{tag}"
    psql(container, "postgres", f"CREATE DATABASE {source};")
    try:
        yield container, source, target
    finally:
        for name in (source, target):
            psql(container, "postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE);")


def age_setup(tmp_path: Path, env: dict[str, str]) -> tuple[Path, bool]:
    """An identity file, and whether real age is in use."""
    age, keygen = shutil.which("age"), shutil.which("age-keygen")
    identity = tmp_path / "identity.txt"
    if age and keygen:
        subprocess.run([keygen, "-o", str(identity)], capture_output=True, check=True)  # noqa: S603
        recipient = subprocess.run(  # noqa: S603
            [keygen, "-y", str(identity)], capture_output=True, text=True, check=True
        ).stdout.strip()
        env["BACKUP_AGE_RECIPIENT"] = recipient
        return identity, True
    stub(Path(env["STUB_BIN"]), "age", AGE_STUB)
    identity.write_text("stub identity\n", encoding="utf-8")
    return identity, False


@pytest.mark.integration
def test_backup_then_restore_into_a_new_database_gives_the_same_rows(
    tmp_path: Path, scratch_dbs: tuple[str, str, str]
) -> None:
    container, source, target = scratch_dbs
    psql(container, source, SEED)
    env = base_env(tmp_path, PG_CONTAINER=container, PG_DATABASE=source)
    identity, real_age = age_setup(tmp_path, env)

    backup = run(BACKUP, env, "--stamp", STAMP)
    assert backup.returncode == 0, backup.stderr

    name = f"{source}-{STAMP}"
    store = tmp_path / "store"
    for prefix in ("daily", "monthly"):
        assert (store / prefix / f"{name}.dump.age").is_file()
        assert (store / prefix / f"{name}.manifest.tsv").is_file()
    manifest = read(store / "daily" / f"{name}.manifest.tsv").splitlines()
    assert manifest == ['other."Odd Name"\t2', "public.empty_table\t0", "public.thing\t3"]
    encrypted = (store / "daily" / f"{name}.dump.age").read_bytes()
    assert not encrypted.startswith(b"PGDMP")
    if real_age:
        assert encrypted.startswith(b"age-encryption.org/v1")
    dump_file = (store / "monthly" / f"{name}.dump.age").as_posix()

    restore = run(
        RESTORE,
        env,
        "--target",
        target,
        "--identity",
        identity.as_posix(),
        "--file",
        dump_file,
    )
    assert restore.returncode == 0, restore.stderr
    assert f"restore: {target} matches the manifest, 3 tables" in restore.stdout
    assert psql(container, target, ROWS) == psql(container, source, ROWS)
    assert "two\nlines\tand tab" in psql(container, target, ROWS)

    again = run(
        RESTORE,
        env,
        "--target",
        target,
        "--identity",
        identity.as_posix(),
        "--file",
        dump_file,
    )
    assert again.returncode == 3
    assert "already exists" in again.stderr

    prod = run(
        RESTORE,
        env,
        "--target",
        source,
        "--force-prod",
        "--identity",
        identity.as_posix(),
        "--file",
        dump_file,
    )
    assert prod.returncode == 3
    assert f"{source} holds 3 tables; it is never overwritten" in prod.stderr

    argv = read(tmp_path / "calls.log")
    assert argv.count("-X PUT") == 4
    assert argv.count("curl -q ") == 4
    assert SECRET not in argv
    assert SECRET in read(tmp_path / "curl.cfg")
    for result in (backup, restore, again, prod):
        assert SECRET not in result.stdout + result.stderr


@pytest.mark.integration
def test_restore_reports_a_manifest_mismatch(
    tmp_path: Path, scratch_dbs: tuple[str, str, str]
) -> None:
    container, source, target = scratch_dbs
    psql(container, source, SEED)
    env = base_env(tmp_path, PG_CONTAINER=container, PG_DATABASE=source)
    identity, _ = age_setup(tmp_path, env)
    assert run(BACKUP, env, "--stamp", STAMP).returncode == 0
    name = f"{source}-{STAMP}"
    manifest = tmp_path / "store" / "daily" / f"{name}.manifest.tsv"
    manifest.write_bytes(manifest.read_bytes().replace(b"public.thing\t3", b"public.thing\t4"))
    result = run(
        RESTORE,
        env,
        "--target",
        target,
        "--identity",
        identity.as_posix(),
        "--file",
        (tmp_path / "store" / "daily" / f"{name}.dump.age").as_posix(),
    )
    assert result.returncode == 1
    assert "does not match the manifest" in result.stderr
    assert "< public.thing\t4" in result.stderr
    assert "> public.thing\t3" in result.stderr
