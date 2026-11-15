"""The extraction job against a migrated, seeded schema, as the app role."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.db.helpers import open_in_schema
from tests.sources.helpers import FakeStore

from refinery_watch.db.connect import Conn
from refinery_watch.extract.pipeline import HashMismatch, load_document_text, pending_documents
from refinery_watch.extract.prefilter import build_term_matcher
from refinery_watch.extract.prompt import PROMPT_VERSION
from refinery_watch.extract.reference import load_refineries
from refinery_watch.sources.store import NewDocument, Stored, start_run, store_document
from refinery_watch.sources.text import content_sha256, decode_html, page_text

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "extract"
FETCHED = datetime(2026, 9, 4, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(seeded_schema: str, app_url: str) -> Iterator[Conn]:
    c = open_in_schema(app_url, seeded_schema)
    yield c
    c.close()


def store_article(
    conn: Conn,
    store: FakeStore,
    name: str,
    *,
    headline: str | None = "Feed title for the item",
    sha: str | None = None,
    fetched_at: datetime = FETCHED,
) -> int:
    """Stores a fixture page the way hp_rss.run does. Returns the raw_document id."""
    original = (FIXTURES / name).read_bytes()
    page = page_text(decode_html(original, "utf-8"))
    matcher = build_term_matcher(load_refineries(conn))
    run_id = start_run(conn, "fetch_hp_news", interval_min=0)
    assert run_id is not None
    result = store_document(
        conn,
        store,
        run_id,
        NewDocument(
            source_id="hp_news",
            url=f"https://hp.example.com/{name}",
            original=original,
            ext="html",
            content_type="text/html",
            content_sha256=sha or content_sha256(page.title, page.text),
            headline=headline,
            body_chars=len(page.text),
            fetched_at=fetched_at,
            published=None,
            prefilter_terms=tuple(matcher((headline or page.title or "") + "\n" + page.text)),
        ),
    )
    conn.execute(
        "UPDATE job_run SET status = 'ok', finished_at = clock_timestamp() WHERE id = %s",
        (run_id,),
    )
    conn.commit()
    assert isinstance(result, Stored), result
    return result.raw_document_id


def raw(
    conn: Conn,
    n: int,
    *,
    content_type: str | None = "text/html",
    prefilter: bool = True,
    source: str = "hp_news",
    fetched_at: datetime = FETCHED,
) -> int:
    row = conn.execute(
        "INSERT INTO raw_document (source_id, url, content_sha256, object_key, content_type,"
        " body_chars, fetched_at, prefilter_passed, prefilter_terms)"
        " VALUES (%s, %s, %s, %s, %s, 100, %s, %s, %s) RETURNING id",
        (
            source,
            f"https://example.test/p/{n}",
            f"{n:064x}",
            f"raw/{source}/{n:064x}.html",
            content_type,
            fetched_at,
            prefilter,
            ["shut", "refinery:R9001"] if prefilter else [],
        ),
    ).fetchone()
    conn.commit()
    assert row is not None
    return int(row["id"])


def extraction(conn: Conn, doc: int, status: str, version: str = PROMPT_VERSION) -> None:
    conn.execute(
        "INSERT INTO extraction (raw_document_id, model, prompt_version, tokens_in, tokens_out,"
        " cost_usd, status, output, error) VALUES (%s, 'm', %s, 1, 1, 0, %s, %s, %s)",
        (
            doc,
            version,
            status,
            "{}" if status == "ok" else None,
            None if status == "ok" else "failed",
        ),
    )
    conn.commit()


def test_pending_documents_skips_each_finished_or_excluded_case(conn: Conn) -> None:
    ok = raw(conn, 1)
    extraction(conn, ok, "ok")
    invalid = raw(conn, 2)
    extraction(conn, invalid, "invalid_output")
    failed = raw(conn, 3)
    for _ in range(3):
        extraction(conn, failed, "api_error")
    thin = raw(conn, 4)
    conn.execute(
        "INSERT INTO review_item (raw_document_id, candidate, reason)"
        " VALUES (%s, '{}', 'thin_page')",
        (thin,),
    )
    conn.commit()
    raw(conn, 5, prefilter=False)
    raw(conn, 6, content_type="application/json", prefilter=False, source="eia_wpsr")
    raw(conn, 7, content_type=None)
    assert pending_documents(conn, PROMPT_VERSION, 50) == []


def test_pending_documents_keeps_retries_and_other_versions_oldest_first(conn: Conn) -> None:
    later = raw(conn, 11, fetched_at=datetime(2026, 9, 5, tzinfo=UTC))
    other_version = raw(conn, 12)
    extraction(conn, other_version, "ok", version="extract_v0")
    twice_failed = raw(conn, 13)
    extraction(conn, twice_failed, "api_error")
    extraction(conn, twice_failed, "api_error")
    charset = raw(conn, 14, content_type="text/html; charset=utf-8")
    assert pending_documents(conn, PROMPT_VERSION, 50) == [
        other_version,
        twice_failed,
        charset,
        later,
    ]
    assert pending_documents(conn, PROMPT_VERSION, 2) == [other_version, twice_failed]


def test_load_document_text_rebuilds_the_hashed_text_with_the_feed_headline(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(conn, store, "testville_fire.html", headline="Feed: Testville fire")
    text = load_document_text(conn, store, doc)
    page = page_text(decode_html((FIXTURES / "testville_fire.html").read_bytes(), None))
    assert page.title != "Feed: Testville fire"
    assert text.body == page.text
    assert text.headline == "Feed: Testville fire"
    assert text.raw_document_id == doc
    assert text.source.id == "hp_news"
    assert text.publication_date == FETCHED.date()
    assert text.body_truncated is False
    assert conn.info.transaction_status.name == "IDLE"


def test_load_document_text_falls_back_to_the_page_title(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(conn, store, "testville_restart.html", headline=None)
    text = load_document_text(conn, store, doc)
    assert text.headline == "Testville crude unit restarted | Invented Wire"


def test_load_document_text_refuses_a_hash_mismatch(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(conn, store, "testville_fire.html", sha="f" * 64)
    with pytest.raises(HashMismatch):
        load_document_text(conn, store, doc)


def test_the_store_is_read_with_no_transaction_open(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(conn, store, "testville_fire.html")
    states: list[str] = []

    class WatchingStore:
        def get(self, key: str) -> bytes:
            states.append(conn.info.transaction_status.name)
            return store.get(key)

    load_document_text(conn, WatchingStore(), doc)
    assert states == ["IDLE"]
