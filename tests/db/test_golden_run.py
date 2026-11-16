"""The golden runner end to end, in replay, on throwaway schemas. No API call is made."""

import shutil
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from refinery_watch.extract import golden
from refinery_watch.extract.golden import GoldenRefused, run_golden
from refinery_watch.llm.pricing import EXTRACT_MODEL, PRICES, ModelPrice, RateCard

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
GOLDEN = FIXTURES / "extract" / "golden_invented.json"
SAVED = FIXTURES / "extract" / "golden_runs"
PAGES = {
    "g901": "testville_fire.html",
    "g902": "testville_fire_again.html",
    "g903": "samplebay_short.html",
}
# Input at 1 USD per million tokens, output free, no long card: each saved call of 300,000
# input tokens costs 0.30, while each estimate stays near 0.01 to 0.04.
INPUT_PRICED = {
    EXTRACT_MODEL: ModelPrice(
        RateCard(Decimal(1), Decimal(0)), None, 100_000, Decimal(0), Decimal(0)
    )
}


@pytest.fixture
def pages(tmp_path: Path) -> Path:
    folder = tmp_path / "pages"
    folder.mkdir()
    for article, name in PAGES.items():
        shutil.copy(FIXTURES / "extract" / name, folder / f"{article}.html")
    return folder


@pytest.fixture
def refineries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REFINERIES_CSV_PATH", str(FIXTURES / "seed" / "refineries_small.csv"))


def golden_schemas(url: str) -> list[str]:
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'rw_golden_%' ORDER BY 1"
        ).fetchall()
    return [r["nspname"] for r in rows]


def log_rows(url: str, schema: str) -> list[dict[str, Any]]:
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        rows = conn.execute(f"SELECT * FROM {schema}.golden_run ORDER BY id").fetchall()
    return [dict(r) for r in rows]


@pytest.fixture
def clean(pg_server: str) -> Iterator[None]:
    before = set(golden_schemas(pg_server))
    yield
    with psycopg.connect(pg_server, autocommit=True) as conn:
        for name in set(golden_schemas(pg_server)) - before:
            conn.execute(f"DROP SCHEMA {name} CASCADE")


def replay(url: str, pages: Path, out: Path, log_schema: str, **over: Any) -> golden.GoldenReport:
    args: dict[str, Any] = {
        "live": False,
        "replay_dir": SAVED,
        "max_usd": Decimal("2.00"),
        "out_dir": out,
        "log_schema": log_schema,
    }
    args.update(over)
    return run_golden(url, GOLDEN, pages, **args)


def test_a_replay_run_scores_logs_and_drops_its_schema(
    pg_server: str, fresh_schema: str, pages: Path, tmp_path: Path, refineries: None, clean: None
) -> None:
    before = golden_schemas(pg_server)
    kinds: list[str] = []
    real = golden._spend

    def spend_and_check(conn: Any, run_id: int) -> Any:
        rows = conn.execute("SELECT run_kind FROM extraction").fetchall()
        kinds.extend(r["run_kind"] for r in rows)
        return real(conn, run_id)

    golden_spend = pytest.MonkeyPatch()
    golden_spend.setattr(golden, "_spend", spend_and_check)
    try:
        report = replay(pg_server, pages, tmp_path / "out", fresh_schema)
    finally:
        golden_spend.undo()
    assert golden_schemas(pg_server) == before
    assert kinds == ["eval", "eval", "eval"]
    assert report.cap_usd == Decimal("2.00")
    assert report.cost_usd == 0
    assert report.events_extracted.predicted == 4
    assert report.negatives_held == (1, 1)
    (row,) = log_rows(pg_server, fresh_schema)
    assert row["mode"] == "replay"
    assert (row["calls"], row["tokens_in"], row["tokens_out"]) == (3, 900_000, 900)
    assert row["cost_usd"] == Decimal("0.000000")
    assert row["stopped_by_cap"] is False
    assert row["max_usd"] == Decimal("2.000000")
    files = sorted((tmp_path / "out" / "results").iterdir())
    assert [f.suffix for f in files] == [".json", ".md"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "Test Oil Co" not in text
        assert "crude unit at its Testville" not in text
        assert "Invented headline" not in text


def test_the_run_cap_stops_at_the_third_article(
    pg_server: str, fresh_schema: str, pages: Path, tmp_path: Path, refineries: None, clean: None
) -> None:
    report = replay(
        pg_server,
        pages,
        tmp_path / "out",
        fresh_schema,
        max_usd=Decimal("0.50"),
        prices=INPUT_PRICED,
    )
    statuses = {a.article: a.status for a in report.per_article}
    assert statuses["g903"] == "not run (cap)"
    (row,) = log_rows(pg_server, fresh_schema)
    assert row["stopped_by_cap"] is True
    assert row["calls"] == 2
    assert row["cost_usd"] == Decimal("0.600000")
    assert report.cost_usd == Decimal("0.600000")


def test_the_cap_is_max_usd_whatever_the_daily_cap(
    pg_server: str,
    fresh_schema: str,
    pages: Path,
    tmp_path: Path,
    refineries: None,
    clean: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_DAILY_CAP_USD", "0.50")
    full = replay(pg_server, pages, tmp_path / "a", fresh_schema)
    small = replay(pg_server, pages, tmp_path / "b", fresh_schema, max_usd=Decimal("0.30"))
    assert (full.cap_usd, full.max_usd) == (Decimal("2.00"), Decimal("2.00"))
    assert (small.cap_usd, small.max_usd) == (Decimal("0.30"), Decimal("0.30"))


def test_a_missing_log_table_is_refused_before_the_run_schema(
    pg_server: str, empty_schema: str, pages: Path, tmp_path: Path, refineries: None, clean: None
) -> None:
    before = golden_schemas(pg_server)
    with pytest.raises(GoldenRefused, match="migrate the local database to head") as info:
        replay(pg_server, pages, tmp_path / "out", empty_schema)
    assert info.value.exit_code == 1
    assert golden_schemas(pg_server) == before


def test_an_estimate_over_the_cap_is_refused_before_any_schema(
    pg_server: str, fresh_schema: str, pages: Path, tmp_path: Path, refineries: None, clean: None
) -> None:
    before = golden_schemas(pg_server)
    with pytest.raises(GoldenRefused, match="estimate") as info:
        replay(
            pg_server,
            pages,
            tmp_path / "out",
            fresh_schema,
            max_usd=Decimal("0.000001"),
            prices=PRICES,
        )
    assert info.value.exit_code == 1
    assert golden_schemas(pg_server) == before


def test_a_failed_log_write_keeps_the_schema_and_exits_one(
    pg_server: str,
    fresh_schema: str,
    pages: Path,
    tmp_path: Path,
    refineries: None,
    clean: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = set(golden_schemas(pg_server))

    def fail(*args: object, **kwargs: object) -> int:
        raise RuntimeError("log table locked")

    monkeypatch.setattr(golden, "write_golden_run", fail)
    with pytest.raises(GoldenRefused) as info:
        replay(pg_server, pages, tmp_path / "out", fresh_schema)
    assert info.value.exit_code == 1
    kept = set(golden_schemas(pg_server)) - before
    assert len(kept) == 1
    assert kept.pop() in str(info.value)


def test_a_non_loopback_url_is_refused_before_connecting(
    pages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_connect(*args: object, **kwargs: object) -> None:
        raise AssertionError("connected")

    monkeypatch.setattr(golden, "_admin", no_connect)
    monkeypatch.setattr(golden, "_open", no_connect)
    for url in (
        "postgresql://u:p@db.example.com:5432/x",
        "postgresql://u:p@127.0.0.1:5432/x?host=db.example.com",
    ):
        with pytest.raises(GoldenRefused) as info:
            replay(url, pages, tmp_path / "out", "public")
        assert info.value.exit_code == 2


@pytest.mark.parametrize("bad", ["2.01", "0", "-1", "NaN", "0.0000001"])
def test_run_golden_checks_max_usd_before_any_schema(
    pg_server: str,
    fresh_schema: str,
    pages: Path,
    tmp_path: Path,
    refineries: None,
    clean: None,
    bad: str,
) -> None:
    before = golden_schemas(pg_server)
    with pytest.raises(GoldenRefused) as info:
        replay(pg_server, pages, tmp_path / "out", fresh_schema, max_usd=Decimal(bad))
    assert info.value.exit_code == 2
    assert golden_schemas(pg_server) == before
    assert log_rows(pg_server, fresh_schema) == []


def test_an_out_dir_inside_the_repository_is_refused_before_any_schema(
    pg_server: str, fresh_schema: str, pages: Path, refineries: None, clean: None
) -> None:
    before = golden_schemas(pg_server)
    inside = golden.REPO_ROOT / "docs" / "specs" / "golden-results"
    with pytest.raises(GoldenRefused, match="outside the repository") as info:
        replay(pg_server, pages, inside, fresh_schema)
    assert info.value.exit_code == 2
    assert golden_schemas(pg_server) == before
    assert not inside.exists() or not any(inside.iterdir())


def test_a_run_failure_stays_the_cause_when_the_log_write_also_fails(
    pg_server: str,
    fresh_schema: str,
    pages: Path,
    tmp_path: Path,
    refineries: None,
    clean: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_extract(*args: object, **kwargs: object) -> Any:
        raise RuntimeError("extraction broke")

    def broken_log(*args: object, **kwargs: object) -> int:
        raise RuntimeError("log table locked")

    monkeypatch.setattr(golden, "_extract_all", broken_extract)
    monkeypatch.setattr(golden, "write_golden_run", broken_log)
    with pytest.raises(GoldenRefused) as info:
        replay(pg_server, pages, tmp_path / "out", fresh_schema)
    assert isinstance(info.value.__cause__, RuntimeError)
    assert str(info.value.__cause__) == "extraction broke"


def test_a_run_failure_alone_propagates_and_the_run_is_still_logged(
    pg_server: str,
    fresh_schema: str,
    pages: Path,
    tmp_path: Path,
    refineries: None,
    clean: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_extract(*args: object, **kwargs: object) -> Any:
        raise RuntimeError("extraction broke")

    before = golden_schemas(pg_server)
    monkeypatch.setattr(golden, "_extract_all", broken_extract)
    with pytest.raises(RuntimeError, match="extraction broke"):
        replay(pg_server, pages, tmp_path / "out", fresh_schema)
    assert golden_schemas(pg_server) == before
    (row,) = log_rows(pg_server, fresh_schema)
    assert row["calls"] == 0
