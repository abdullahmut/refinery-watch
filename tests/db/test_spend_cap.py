"""The spend reader's day edges and the spend lock between two connections."""

import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from pydantic import BaseModel
from tests.db.helpers import add_document, open_in_schema, wait_for_lock_waiter
from tests.llm.fake_api import FakeMessagesAPI, response

from refinery_watch.db.connect import Conn
from refinery_watch.llm.client import CallOutcome, CappedClient, LlmRequest
from refinery_watch.llm.pricing import EXTRACT_MODEL
from refinery_watch.llm.spend import cap_allows, lock_spend, spent_in_run_usd, spent_today_usd

pytestmark = pytest.mark.integration

ONE_SECOND = timedelta(seconds=1)


class Probe(BaseModel):
    a: int
    b: str


def probe_request() -> LlmRequest:
    return LlmRequest(
        purpose="extraction",
        model=EXTRACT_MODEL,
        system="s",
        user="u",
        max_tokens=16,
        output_format=Probe,
        effort="low",
        thinking_disabled=True,
    )


def day_start(conn: Conn, tz: str) -> datetime:
    """Midnight today in tz, as an aware UTC instant, by the database clock."""
    row = conn.execute(
        "SELECT date_trunc('day', clock_timestamp() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s AS t",
        {"tz": tz},
    ).fetchone()
    assert row is not None
    start: datetime = row["t"]
    return start


def add_extraction(
    conn: Conn,
    cost: str,
    called_at: datetime | None = None,
    n: int = 1,
    *,
    run_kind: str = "production",
    job_run_id: int | None = None,
) -> None:
    doc = add_document(conn, n)
    if run_kind == "production":
        conn.execute(
            "INSERT INTO extraction (raw_document_id, job_run_id, model, prompt_version,"
            " called_at, tokens_in, tokens_out, cost_usd, status, output)"
            " VALUES (%s, %s, 'test-model', 'extract_v1', coalesce(%s, clock_timestamp()), 10, 1,"
            " %s, 'ok', '{}')",
            (doc, job_run_id, called_at, Decimal(cost)),
        )
        return
    conn.execute(
        "INSERT INTO extraction (raw_document_id, job_run_id, model, prompt_version, called_at,"
        " tokens_in, tokens_out, cost_usd, status, output, run_kind)"
        " VALUES (%s, %s, 'test-model', 'extract_v1', coalesce(%s, clock_timestamp()), 10, 1,"
        " %s, 'ok', '{}', %s)",
        (doc, job_run_id, called_at, Decimal(cost), run_kind),
    )


def test_utc_day_edges(db: Conn) -> None:
    start = day_start(db, "UTC")
    add_extraction(db, "0.000100", start - ONE_SECOND, n=1)
    add_extraction(db, "0.000200", start, n=2)
    assert spent_today_usd(db, "UTC") == Decimal("0.000200")


def test_dubai_day_edges(db: Conn) -> None:
    start = day_start(db, "Asia/Dubai")
    add_extraction(db, "0.000100", start - ONE_SECOND, n=1)
    add_extraction(db, "0.000200", start, n=2)
    assert spent_today_usd(db, "Asia/Dubai") == Decimal("0.000200")


def test_dubai_day_starts_at_twenty_hundred_utc(db: Conn) -> None:
    start = day_start(db, "Asia/Dubai").astimezone(UTC)
    assert (start.hour, start.minute, start.second) == (20, 0, 0)


def test_note_summary_cost_is_counted(db: Conn) -> None:
    start = day_start(db, "UTC")
    add_extraction(db, "0.000100", start, n=1)
    db.execute(
        "INSERT INTO note (note_date, as_of, status, figures, body_text, body_html, summary,"
        " summary_model, summary_called_at, summary_tokens_in, summary_tokens_out,"
        " summary_cost_usd) VALUES (%s, %s, 'built', '{}', 't', 't', 's', 'm', %s, 1, 1, 0.01)",
        (start.date(), start, start),
    )
    assert spent_today_usd(db, "UTC") == Decimal("0.010100")


def _second_check(conn: Conn, out: list[tuple[Decimal, bool]]) -> None:
    lock_spend(conn)
    spent = spent_today_usd(conn, "UTC")
    out.append((spent, cap_allows(spent, Decimal("0.02"), Decimal("1.50"))))
    conn.rollback()


def test_second_check_waits_for_the_first_and_sees_its_spend(
    fresh_schema: str, pg_server: str, app_url: str
) -> None:
    started = time.monotonic()
    with psycopg.connect(pg_server, autocommit=True, options=f"-c search_path={fresh_schema}") as o:
        o.execute(
            "INSERT INTO source (id, name, tier, region_focus, access_method, feed_url,"
            " article_url_pattern, robots_status, fetch_interval_min)"
            " VALUES ('fixture_src', 'Fixture source', 2, 'Global', 'rss',"
            " 'https://example.test/feed', 'https://example.test/<id>', 'open', 60)"
        )
    a = open_in_schema(app_url, fresh_schema)
    b = open_in_schema(app_url, fresh_schema)
    watcher = open_in_schema(app_url, fresh_schema)
    result: list[tuple[Decimal, bool]] = []
    try:
        lock_spend(a)
        thread = threading.Thread(target=_second_check, args=(b, result))
        thread.start()
        wait_for_lock_waiter(watcher)
        assert thread.is_alive(), "the second check did not wait for the spend lock"
        add_extraction(a, "1.49")
        a.commit()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert result == [(Decimal("1.490000"), False)]
    finally:
        for conn in (a, b, watcher):
            conn.close()
    assert time.monotonic() - started < 10


def new_job_run(conn: Conn, job: str) -> int:
    row = conn.execute("INSERT INTO job_run (job) VALUES (%s) RETURNING id", (job,)).fetchone()
    assert row is not None
    return int(row["id"])


def test_the_production_cap_ignores_eval_spend(db: Conn) -> None:
    run_id = new_job_run(db, "golden_score")
    add_extraction(db, "1.45", n=1, run_kind="eval", job_run_id=run_id)
    add_extraction(db, "1.40", n=2)
    spent = spent_today_usd(db, "UTC")
    assert spent == Decimal("1.400000")
    assert cap_allows(spent, Decimal("0.10"), Decimal("1.50"))
    assert not cap_allows(spent, Decimal("0.11"), Decimal("1.50"))


def test_run_spend_sums_only_eval_rows_of_that_run(db: Conn) -> None:
    mine = new_job_run(db, "golden_score")
    other = new_job_run(db, "golden_other")
    add_extraction(db, "0.30", n=1, run_kind="eval", job_run_id=mine)
    add_extraction(db, "0.20", n=2, run_kind="eval", job_run_id=mine)
    add_extraction(db, "0.70", n=3, run_kind="eval", job_run_id=other)
    add_extraction(db, "0.90", n=4, job_run_id=mine)
    assert spent_in_run_usd(db, mine) == Decimal("0.500000")
    assert spent_in_run_usd(db, other) == Decimal("0.700000")


def test_an_eval_call_and_a_production_call_share_the_spend_lock(
    seeded_schema: str, app_url: str, pg_server: str
) -> None:
    # The eval side is the owner, as in the golden runner: the app role cannot tag eval.
    a = open_in_schema(pg_server, seeded_schema)
    b = open_in_schema(app_url, seeded_schema)
    watcher = open_in_schema(app_url, seeded_schema)
    run_id = new_job_run(a, "golden_score")
    a.commit()
    results: list[CallOutcome] = []
    waited: list[bool] = []

    def record_on(conn: Conn, kind: str, job: int | None, n: int) -> Any:
        def record(outcome: CallOutcome) -> None:
            add_extraction(conn, str(outcome.cost_usd), n=n, run_kind=kind, job_run_id=job)

        return record

    production = CappedClient(
        FakeMessagesAPI(response(parsed=Probe(a=1, b="x"))), cap_usd=Decimal("1.50"), cap_tz="UTC"
    )

    def production_call() -> None:
        results.append(production.call(b, probe_request(), record_on(b, "production", None, 2)))
        b.commit()

    thread = threading.Thread(target=production_call)

    def start_production_while_holding_the_lock() -> None:
        thread.start()
        wait_for_lock_waiter(watcher)
        waited.append(thread.is_alive())

    eval_api = FakeMessagesAPI(response(parsed=Probe(a=1, b="x")))
    eval_api.before = start_production_while_holding_the_lock
    evaluating = CappedClient(eval_api, cap_usd=Decimal("2.00"), cap_tz="UTC", eval_run_id=run_id)
    try:
        evaluating.call(a, probe_request(), record_on(a, "eval", run_id, 1))
        a.commit()
        thread.join(timeout=5)
        assert waited == [True]
        assert not thread.is_alive()
        assert [r.status for r in results] == ["ok"]
        assert spent_in_run_usd(a, run_id) > 0
        a.commit()
    finally:
        for conn in (a, b, watcher):
            conn.close()
