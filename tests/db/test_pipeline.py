"""The extraction job against a migrated, seeded schema, as the app role."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.db.helpers import open_in_schema
from tests.llm.fake_api import FakeMessagesAPI, response
from tests.sources.helpers import FakeStore

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import WRITE_LOCK_KEY
from refinery_watch.extract import pipeline, resolve
from refinery_watch.extract.matching import RefineryMatcher
from refinery_watch.extract.pipeline import (
    DocumentResult,
    HashMismatch,
    extract_document,
    load_document_text,
    pending_documents,
)
from refinery_watch.extract.prefilter import build_term_matcher
from refinery_watch.extract.prompt import PROMPT_VERSION
from refinery_watch.extract.reference import load_refineries
from refinery_watch.extract.validate import Candidate
from refinery_watch.llm.client import CappedClient
from refinery_watch.objects import RawReader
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


RESPONSES = FIXTURES / "responses"
CAP = Decimal("1.50")


def answer(name: str) -> dict[str, Any]:
    """A fake API response body from a saved fixture."""
    saved: dict[str, Any] = json.loads((RESPONSES / name).read_text(encoding="utf-8"))
    text = json.dumps(saved.pop("output")) if "output" in saved else saved.pop("text")
    return response(text, **saved)


class Job:
    """One job run with a fake API and a dict store, on the app connection."""

    def __init__(self, conn: Conn, *answers: dict[str, Any] | BaseException) -> None:
        self.conn = conn
        self.store = FakeStore()
        self.api = FakeMessagesAPI(*answers)
        self.client = CappedClient(self.api, cap_usd=CAP, cap_tz="UTC")
        refs = load_refineries(conn)
        self.refs = {r.id: r for r in refs}
        self.matcher = RefineryMatcher(refs)
        run_id = start_run(conn, "extract", interval_min=0)
        assert run_id is not None
        self.run_id = run_id

    def extract(self, doc: int, store: RawReader | None = None) -> DocumentResult:
        return extract_document(
            self.conn,
            self.client,
            store or self.store,
            self.matcher,
            self.refs,
            doc,
            self.run_id,
        )

    def scalar(self, sql: str, *params: object) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        self.conn.commit()
        assert row is not None
        return next(iter(row.values()))

    def reviews(self) -> list[tuple[str, str | None]]:
        rows = self.conn.execute("SELECT reason, detail FROM review_item ORDER BY id").fetchall()
        self.conn.commit()
        return [(r["reason"], r["detail"]) for r in rows if r["reason"] != "thin_page"]


def write_lock_held_by(watcher: Conn, pid: int) -> bool:
    row = watcher.execute(
        "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND objid = %s"
        " AND pid = %s AND granted",
        (WRITE_LOCK_KEY, pid),
    ).fetchone()
    watcher.rollback()
    assert row is not None
    return bool(row["n"])


class WatchingStore:
    """Fails the test if a read happens inside a transaction or under the write lock."""

    def __init__(self, conn: Conn, watcher: Conn, store: FakeStore, log: list[str]) -> None:
        self.conn = conn
        self.watcher = watcher
        self.store = store
        self.log = log

    def get(self, key: str) -> bytes:
        assert self.conn.info.transaction_status.name == "IDLE", "store read in a transaction"
        assert not write_lock_held_by(self.watcher, self.conn.info.backend_pid)
        self.log.append("store")
        return self.store.get(key)


def watch_api(job: "Job", watcher: Conn, log: list[str]) -> None:
    def before_send() -> None:
        assert not write_lock_held_by(watcher, job.conn.info.backend_pid), "call under lock"
        log.append("api")

    job.api.before = before_send


ARTICLES = ("testville_fire.html", "testville_fire_again.html", "testville_restart.html")
ANSWERS = ("fire_three_units.json", "fire_again.json", "restart.json")


def test_no_outside_call_happens_under_the_write_lock(
    conn: Conn, seeded_schema: str, app_url: str
) -> None:
    job = Job(conn, *(answer(a) for a in ANSWERS))
    docs = [
        store_article(conn, job.store, name, fetched_at=FETCHED + timedelta(minutes=i))
        for i, name in enumerate(ARTICLES)
    ]
    watcher = open_in_schema(app_url, seeded_schema)
    log: list[str] = []
    watch_api(job, watcher, log)
    try:
        results = [job.extract(d, WatchingStore(conn, watcher, job.store, log)) for d in docs]
    finally:
        watcher.close()
    assert log == ["store", "api"] * 3
    assert [(r.written, r.corroborated) for r in results] == [(3, 0), (0, 1), (1, 0)]
    ends = job.scalar("SELECT ends_event_id FROM outage_event WHERE event_type = 'restart'")
    assert ends is not None


def test_a_document_is_paid_for_before_its_rows_are_written(conn: Conn) -> None:
    job = Job(conn, answer("fire_three_units.json"))
    doc = store_article(conn, job.store, "testville_fire.html")
    result = job.extract(doc)
    assert result.called
    assert result.extraction_ok
    row = conn.execute(
        "SELECT model, prompt_version, tokens_in, tokens_out, cost_usd, status, job_run_id,"
        " output IS NOT NULL AS has_output FROM extraction WHERE raw_document_id = %s",
        (doc,),
    ).fetchone()
    conn.commit()
    assert row is not None
    assert row["status"] == "ok"
    assert row["prompt_version"] == PROMPT_VERSION
    assert row["cost_usd"] > 0
    assert row["job_run_id"] == job.run_id
    assert row["has_output"]
    assert job.scalar("SELECT count(*) FROM outage_event") == 3
    linked = job.scalar(
        "SELECT count(DISTINCT extraction_id) FROM event_source WHERE raw_document_id = %s", doc
    )
    assert linked == 1
    assert sorted(job.reviews()) == [
        ("model_needs_review", "restart date not given"),
        ("unmatched_refinery", "Nowhere Bay refinery"),
    ]


def test_invalid_output_is_paid_and_reviewed_with_no_event(conn: Conn) -> None:
    job = Job(conn, answer("invalid.json"))
    doc = store_article(conn, job.store, "testville_fire.html")
    job.extract(doc)
    row = conn.execute(
        "SELECT status, cost_usd, error FROM extraction WHERE raw_document_id = %s", (doc,)
    ).fetchone()
    conn.commit()
    assert row is not None
    assert row["status"] == "invalid_output"
    assert row["cost_usd"] > 0
    assert [r for r, _ in job.reviews()] == ["invalid_output"]
    assert job.scalar("SELECT count(*) FROM outage_event") == 0


def test_a_refusal_is_reviewed_with_its_category(conn: Conn) -> None:
    job = Job(conn, answer("refusal.json"))
    doc = store_article(conn, job.store, "testville_fire.html")
    job.extract(doc)
    ((reason, detail),) = job.reviews()
    assert reason == "model_refusal"
    assert detail is not None
    assert "general_harms" in detail
    assert "declined by policy" in detail
    status = job.scalar("SELECT status FROM extraction WHERE raw_document_id = %s", doc)
    assert status == "invalid_output"


def test_an_error_on_the_second_candidate_keeps_the_first_and_the_paid_row(
    conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(conn, answer("fire_three_units.json"), answer("short.json"))
    first = store_article(conn, job.store, "testville_fire.html")
    second = store_article(
        conn, job.store, "samplebay_short.html", fetched_at=FETCHED + timedelta(hours=1)
    )
    real = resolve.write_candidate
    calls: list[int] = []

    def failing(c: Conn, cand: Candidate) -> object:
        calls.append(1)
        if len(calls) == 2:
            c.execute("SELECT 1")
            raise RuntimeError("write failed")
        return real(c, cand)

    monkeypatch.setattr(pipeline, "write_candidate", failing)
    job.extract(first)
    monkeypatch.setattr(pipeline, "write_candidate", real)
    job.extract(second)
    assert job.scalar("SELECT count(*) FROM outage_event WHERE refinery_id = 'R9001'") == 1
    assert job.scalar("SELECT count(*) FROM extraction WHERE raw_document_id = %s", first) == 1
    row = conn.execute(
        "SELECT candidate, detail FROM review_item WHERE reason = 'pipeline_error'"
    ).fetchone()
    conn.commit()
    assert row is not None
    assert row["detail"] == "RuntimeError: write failed"
    assert [c["unit_code"] for c in row["candidate"]["unwritten"]] == ["VDU", "FCC"]
    assert job.scalar("SELECT count(*) FROM outage_event WHERE refinery_id = 'R9003'") == 1
    assert first not in pending_documents(conn, PROMPT_VERSION, 50)
    conn.commit()


def test_no_candidates_means_no_call(conn: Conn) -> None:
    job = Job(conn)
    doc = store_article(conn, job.store, "testville_fire.html")
    job.matcher = RefineryMatcher([])
    result = job.extract(doc)
    assert not result.called
    assert job.api.calls == []
    assert [r for r, _ in job.reviews()] == ["no_candidates"]


def test_a_short_page_with_no_images_is_sent(conn: Conn) -> None:
    job = Job(conn, answer("short.json"))
    doc = store_article(conn, job.store, "samplebay_short.html")
    assert doc in pending_documents(conn, PROMPT_VERSION, 50)
    conn.commit()
    result = job.extract(doc)
    assert result.called
    assert len(job.api.calls) == 1
    assert result.written == 1


def test_a_hash_mismatch_is_a_pipeline_error_with_no_call(conn: Conn) -> None:
    job = Job(conn)
    doc = store_article(conn, job.store, "testville_fire.html", sha="e" * 64)
    result = job.extract(doc)
    assert not result.called
    assert job.api.calls == []
    ((reason, detail),) = job.reviews()
    assert reason == "pipeline_error"
    assert detail is not None
    assert detail.startswith("HashMismatch")


def test_a_missing_object_is_a_pipeline_error_with_no_call(conn: Conn) -> None:
    job = Job(conn)
    doc = store_article(conn, job.store, "testville_fire.html")
    job.store.objects.clear()
    job.extract(doc)
    assert job.api.calls == []
    ((reason, detail),) = job.reviews()
    assert reason == "pipeline_error"
    assert detail is not None
    assert "NoSuchKey" in detail
