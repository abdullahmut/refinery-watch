"""The spend reader's day edges and the spend lock between two connections."""

import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
from tests.db.helpers import add_document, open_in_schema, wait_for_lock_waiter

from refinery_watch.db.connect import Conn
from refinery_watch.llm.spend import cap_allows, lock_spend, spent_today_usd

pytestmark = pytest.mark.integration

ONE_SECOND = timedelta(seconds=1)


def day_start(conn: Conn, tz: str) -> datetime:
    """Midnight today in tz, as an aware UTC instant, by the database clock."""
    row = conn.execute(
        "SELECT date_trunc('day', clock_timestamp() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s AS t",
        {"tz": tz},
    ).fetchone()
    assert row is not None
    start: datetime = row["t"]
    return start


def add_extraction(conn: Conn, cost: str, called_at: datetime | None = None, n: int = 1) -> None:
    conn.execute(
        "INSERT INTO extraction (raw_document_id, model, prompt_version, called_at, tokens_in,"
        " tokens_out, cost_usd, status, output)"
        " VALUES (%s, 'test-model', 'extract_v1', coalesce(%s, clock_timestamp()), 10, 1, %s,"
        " 'ok', '{}')",
        (add_document(conn, n), called_at, Decimal(cost)),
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
