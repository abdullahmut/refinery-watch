"""The extraction job against a migrated, seeded schema, as the app role."""

import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn, cast

import anthropic
import httpx2
import pytest
from tests.db.helpers import open_in_schema
from tests.llm.fake_api import FakeMessagesAPI, response
from tests.sources.helpers import FakeStore

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import WRITE_LOCK_KEY, Written
from refinery_watch.extract import pipeline, resolve
from refinery_watch.extract.matching import RefineryMatcher
from refinery_watch.extract.pipeline import (
    NOTHING,
    DocumentResult,
    HashMismatch,
    extract_document,
    load_document_text,
    pending_documents,
    run,
)
from refinery_watch.extract.prefilter import build_term_matcher
from refinery_watch.extract.prompt import PROMPT_VERSION
from refinery_watch.extract.reference import load_refineries
from refinery_watch.extract.validate import Candidate
from refinery_watch.llm.client import CappedClient
from refinery_watch.llm.pricing import EXTRACT_MODEL, EXTRACT_TIMEOUT_S, ModelPrice, RateCard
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
    header_charset: str = "utf-8",
    charset: str | None = None,
) -> int:
    """Stores a fixture page the way hp_rss.run does. Returns the raw_document id."""
    original = (FIXTURES / name).read_bytes()
    page = page_text(decode_html(original, header_charset))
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
            charset=charset,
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


def test_a_stored_charset_decodes_the_page_as_it_was_fetched(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(
        conn, store, "header_cp1252.html", header_charset="windows-1252", charset="cp1252"
    )
    text = load_document_text(conn, store, doc)
    assert "Test Oil Co" + chr(0x2019) + "s crude unit" in text.body


def test_the_same_bytes_with_no_stored_charset_still_fail_the_hash(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(conn, store, "header_cp1252.html", header_charset="windows-1252")
    with pytest.raises(HashMismatch):
        load_document_text(conn, store, doc)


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
            raise RuntimeError("write failed: article text")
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
    assert row["detail"] == "write_failed: RuntimeError"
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
    assert detail == "load_failed: HashMismatch"


def test_a_missing_object_is_a_pipeline_error_with_no_call(
    conn: Conn, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="refinery_watch.extract.pipeline")
    job = Job(conn)
    doc = store_article(conn, job.store, "testville_fire.html")
    job.store.objects.clear()
    job.extract(doc)
    assert job.api.calls == []
    ((reason, detail),) = job.reviews()
    assert reason == "pipeline_error"
    assert detail == "load_failed: ObjectStoreError NoSuchKey"
    assert "load_failed: ObjectStoreError NoSuchKey" in caplog.text


def open_review(conn: Conn, doc: int, reason: str, candidate: str) -> int:
    row = conn.execute(
        "INSERT INTO review_item (raw_document_id, candidate, reason, detail)"
        " VALUES (%s, %s, %s, 'x') RETURNING id",
        (doc, candidate, reason),
    ).fetchone()
    conn.commit()
    assert row is not None
    return int(row["id"])


def resolve_as_owner(pg_server: str, schema: str, review_id: int) -> None:
    owner = open_in_schema(pg_server, schema)
    try:
        owner.execute(
            "UPDATE review_item SET resolved_at = clock_timestamp(), resolution = 'dismissed'"
            " WHERE id = %s",
            (review_id,),
        )
        owner.commit()
    finally:
        owner.close()


def test_open_load_reviews_hold_a_document(conn: Conn) -> None:
    load = raw(conn, 21)
    open_review(conn, load, "pipeline_error", '{"stage": "load"}')
    none_found = raw(conn, 22)
    open_review(conn, none_found, "no_candidates", "{}")
    assert pending_documents(conn, PROMPT_VERSION, 50) == []


def test_a_resolved_load_review_releases_the_document(
    conn: Conn, pg_server: str, seeded_schema: str
) -> None:
    doc = raw(conn, 23)
    review = open_review(conn, doc, "pipeline_error", '{"stage": "load"}')
    assert pending_documents(conn, PROMPT_VERSION, 50) == []
    conn.commit()
    resolve_as_owner(pg_server, seeded_schema, review)
    assert pending_documents(conn, PROMPT_VERSION, 50) == [doc]


def test_an_open_write_stage_error_does_not_hold_a_document(conn: Conn) -> None:
    doc = raw(conn, 24)
    open_review(conn, doc, "pipeline_error", '{"unwritten": []}')
    assert pending_documents(conn, PROMPT_VERSION, 50) == [doc]


def test_two_runs_over_a_missing_object_read_once_and_review_once(conn: Conn) -> None:
    store = FakeStore()
    doc = store_article(conn, store, "testville_fire.html")
    store.objects.clear()
    reads: list[str] = []

    class CountingStore:
        def get(self, key: str) -> bytes:
            reads.append(key)
            return store.get(key)

    for _ in range(2):
        run(conn, CappedClient(FakeMessagesAPI(), cap_usd=CAP, cap_tz="UTC"), CountingStore())
    assert len(reads) == 1
    found = conn.execute(
        "SELECT reason FROM review_item WHERE raw_document_id = %s", (doc,)
    ).fetchall()
    conn.commit()
    assert [r["reason"] for r in found] == ["pipeline_error"]


def answer_with(name: str, edit: Any) -> dict[str, Any]:
    """A saved fixture with its output changed by `edit` before it is served."""
    saved: dict[str, Any] = json.loads((RESPONSES / name).read_text(encoding="utf-8"))
    output = saved.pop("output")
    edit(output)
    return response(json.dumps(output), **saved)


def restart_first(output: dict[str, Any]) -> None:
    events = output["events"]
    restart = {**events[0], "event_type": "restart", "start_date": "2026-09-04"}
    output["events"] = [restart, events[0], {**events[1], "evidence": "not in the article"}]


def test_event_outcomes_follow_output_order_with_rows_and_resolutions(conn: Conn) -> None:
    job = Job(conn, answer_with("fire_three_units.json", restart_first))
    doc = store_article(conn, job.store, "testville_fire.html")
    result = job.extract(doc)
    kinds = [(e.event.event_type, e.event.unit_code) for e in result.events]
    assert kinds == [("restart", "CDU"), ("unplanned", "CDU"), ("unplanned", "VDU")]
    restart, outage, rejected = result.events
    assert isinstance(outage.resolution, Written)
    assert outage.row is not None
    assert outage.row.event_type == "unplanned"
    assert isinstance(restart.resolution, Written)
    assert restart.resolution.ends_event_id == outage.resolution.id
    assert (rejected.row, rejected.resolution) == (None, None)
    assert (result.written, result.reviewed) == (2, 3)


def test_unwritten_candidates_keep_their_row_and_no_resolution(
    conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(conn, answer("fire_three_units.json"))
    doc = store_article(conn, job.store, "testville_fire.html")
    real = resolve.write_candidate
    calls: list[int] = []

    def failing(c: Conn, cand: Candidate) -> object:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("write failed")
        return real(c, cand)

    monkeypatch.setattr(pipeline, "write_candidate", failing)
    result = job.extract(doc)
    assert [e.event.unit_code for e in result.events] == ["CDU", "VDU", "FCC"]
    assert isinstance(result.events[0].resolution, Written)
    for unwritten in result.events[1:]:
        assert unwritten.row is not None
        assert unwritten.resolution is None


@pytest.mark.parametrize("fixture", ["invalid.json", "refusal.json"])
def test_a_document_that_never_reached_the_writes_has_no_events(conn: Conn, fixture: str) -> None:
    job = Job(conn, answer(fixture))
    doc = store_article(conn, job.store, "testville_fire.html")
    assert job.extract(doc).events == []


def test_no_candidates_and_load_failures_have_no_events(conn: Conn) -> None:
    job = Job(conn)
    doc = store_article(conn, job.store, "testville_fire.html")
    job.matcher = RefineryMatcher([])
    assert job.extract(doc).events == []
    missing = store_article(conn, job.store, "testville_restart.html")
    job.store.objects.clear()
    assert job.extract(missing).events == []


def _rate_limited() -> anthropic.RateLimitError:
    request = httpx2.Request("POST", "http://127.0.0.1:9/v1/messages")
    return anthropic.RateLimitError(
        "rate limited", response=httpx2.Response(429, request=request), body=None
    )


# Output priced at 300 USD per million tokens and input free, so each estimate is exactly
# 1.2288 USD and each recorded call 0.09 USD: two calls fit under the cap and the third does not.
DEAR = {
    EXTRACT_MODEL: ModelPrice(
        RateCard(Decimal(0), Decimal(300)), None, 100_000, Decimal(0), Decimal(0)
    )
}
DEAR_CAP = Decimal("1.35")


def three_documents(conn: Conn, store: FakeStore) -> list[int]:
    return [
        store_article(conn, store, name, fetched_at=FETCHED + timedelta(minutes=i))
        for i, name in enumerate(ARTICLES)
    ]


def last_run(conn: Conn) -> dict[str, Any]:
    row = conn.execute(
        "SELECT status, error, rows_in, rows_out FROM job_run WHERE job = 'extract'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.commit()
    assert row is not None
    return dict(row)


def test_a_full_run_writes_and_records_every_call(conn: Conn) -> None:
    store = FakeStore()
    docs = three_documents(conn, store)
    api = FakeMessagesAPI(answer("fire_three_units.json"), _rate_limited(), answer("restart.json"))
    client = CappedClient(api, cap_usd=CAP, cap_tz="UTC")
    summary = run(conn, client, store)
    assert summary.documents == 3
    assert summary.calls == 3
    assert summary.written == 4
    assert summary.stopped_by_cap is False
    assert summary.spent_usd > 0
    rows = conn.execute(
        "SELECT raw_document_id, model, prompt_version, tokens_in, tokens_out, cost_usd, status"
        " FROM extraction ORDER BY id"
    ).fetchall()
    conn.commit()
    assert [r["status"] for r in rows] == ["ok", "api_error", "ok"]
    for row in rows:
        assert row["model"]
        assert row["prompt_version"] == PROMPT_VERSION
        assert row["tokens_in"] is not None
        assert row["cost_usd"] is not None
    assert rows[1]["cost_usd"] == 0
    assert last_run(conn) == {"status": "ok", "error": None, "rows_in": 3, "rows_out": 2}
    again = FakeMessagesAPI(answer("fire_again.json"))
    second = run(conn, CappedClient(again, cap_usd=CAP, cap_tz="UTC"), store)
    assert second.documents == 1
    assert len(again.calls) == 1
    assert docs[1] not in pending_documents(conn, PROMPT_VERSION, 50)
    conn.commit()


def test_two_api_failures_in_a_row_fail_the_run_and_file_no_review(conn: Conn) -> None:
    store = FakeStore()
    docs = three_documents(conn, store)
    api = FakeMessagesAPI(_rate_limited(), _rate_limited(), answer("restart.json"))
    summary = run(conn, CappedClient(api, cap_usd=CAP, cap_tz="UTC"), store)
    assert summary.halted == "api_errors"
    assert summary.calls == 2
    assert summary.reviewed == 0
    assert len(api.calls) == 2
    reviews = conn.execute("SELECT count(*) AS n FROM review_item").fetchone()
    conn.commit()
    assert reviews == {"n": 0}
    assert last_run(conn) == {
        "status": "failed",
        "error": "api_errors",
        "rows_in": 3,
        "rows_out": 0,
    }
    assert pending_documents(conn, PROMPT_VERSION, 50) == docs
    conn.commit()


def test_one_api_failure_files_no_review(conn: Conn) -> None:
    job = Job(conn, _rate_limited())
    doc = store_article(conn, job.store, "testville_fire.html")
    result = job.extract(doc)
    assert result.api_failed is True
    assert result.reviewed == 0
    reviews = conn.execute("SELECT count(*) AS n FROM review_item").fetchone()
    conn.commit()
    assert reviews == {"n": 0}


def test_the_run_stops_starting_documents_after_its_budget(conn: Conn) -> None:
    store = FakeStore()
    docs = three_documents(conn, store)
    api = FakeMessagesAPI(*(answer(a) for a in ANSWERS))
    clock = iter([0.0, 0.0, float(pipeline.RUN_BUDGET_S)])
    summary = run(
        conn, CappedClient(api, cap_usd=CAP, cap_tz="UTC"), store, monotonic=lambda: next(clock)
    )
    assert summary.halted == "run_budget"
    assert summary.documents == 1
    assert len(api.calls) == 1
    assert last_run(conn)["status"] == "ok"
    assert last_run(conn)["error"] == "run_budget"
    assert pending_documents(conn, PROMPT_VERSION, 50) == docs[1:]
    conn.commit()


def test_the_run_is_not_swept_as_stale_inside_its_budget() -> None:
    assert (
        timedelta(seconds=pipeline.RUN_BUDGET_S) + timedelta(seconds=EXTRACT_TIMEOUT_S)
        < pipeline.STALE_AFTER
    )


def test_cap_reached_on_the_third_document_stops_the_run(conn: Conn) -> None:
    store = FakeStore()
    docs = three_documents(conn, store)
    api = FakeMessagesAPI(*(answer(a) for a in ANSWERS))
    client = CappedClient(api, cap_usd=DEAR_CAP, cap_tz="UTC", prices=DEAR)
    summary = run(conn, client, store)
    assert summary.stopped_by_cap is True
    assert summary.calls == 2
    assert summary.spent_usd == Decimal("0.180000")
    assert len(api.calls) == 2
    count = conn.execute("SELECT count(*) AS n FROM extraction").fetchone()
    conn.commit()
    assert count == {"n": 2}
    assert last_run(conn) == {"status": "ok", "error": "cap_reached", "rows_in": 3, "rows_out": 2}
    assert pending_documents(conn, PROMPT_VERSION, 50) == [docs[2]]
    conn.commit()


def test_cap_reached_on_the_first_document_is_a_skipped_run(conn: Conn) -> None:
    store = FakeStore()
    three_documents(conn, store)
    api = FakeMessagesAPI(answer("fire_three_units.json"))
    client = CappedClient(api, cap_usd=Decimal("0.000001"), cap_tz="UTC")
    summary = run(conn, client, store)
    assert summary.stopped_by_cap is True
    assert summary.documents == 0
    assert api.calls == []
    assert last_run(conn)["status"] == "skipped"
    assert last_run(conn)["error"] == "cap_reached"


def test_a_second_run_while_one_is_running_is_skipped(
    conn: Conn, seeded_schema: str, app_url: str
) -> None:
    store = FakeStore()
    three_documents(conn, store)
    other = open_in_schema(app_url, seeded_schema)
    try:
        running = start_run(other, "extract", interval_min=0)
        assert running is not None
        api = FakeMessagesAPI()
        summary = run(conn, CappedClient(api, cap_usd=CAP, cap_tz="UTC"), store)
    finally:
        other.close()
    assert summary == NOTHING
    assert api.calls == []
    assert last_run(conn)["status"] == "skipped"
    assert last_run(conn)["error"] == "already running"


def test_an_unexpected_error_fails_the_run_and_propagates(conn: Conn) -> None:
    store = FakeStore()
    three_documents(conn, store)
    api = FakeMessagesAPI(KeyError("article text"))
    with pytest.raises(KeyError):
        run(conn, CappedClient(api, cap_usd=CAP, cap_tz="UTC"), store)
    outcome = last_run(conn)
    assert outcome["status"] == "failed"
    assert outcome["error"] == "KeyError"
    count = conn.execute("SELECT count(*) AS n FROM extraction").fetchone()
    conn.commit()
    assert count == {"n": 0}


def test_main_fails_on_config_before_any_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("APP_DATABASE_URL", "PG_HOST", "PG_APP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    touched: list[str] = []

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        touched.append("called")
        raise AssertionError("no call may happen")

    monkeypatch.setattr(pipeline, "anthropic_api", refuse)
    monkeypatch.setattr(pipeline, "S3RawStore", refuse)
    monkeypatch.setattr(pipeline, "connect", refuse)
    assert pipeline.main(["run"]) != 0
    assert touched == []
    assert "PG_HOST" in capsys.readouterr().err


def test_a_run_tags_every_extraction_row_production(conn: Conn) -> None:
    store = FakeStore()
    three_documents(conn, store)
    api = FakeMessagesAPI(*(answer(a) for a in ANSWERS))
    run(conn, CappedClient(api, cap_usd=CAP, cap_tz="UTC"), store)
    kinds = conn.execute("SELECT DISTINCT run_kind FROM extraction").fetchall()
    conn.commit()
    assert [r["run_kind"] for r in kinds] == ["production"]


def test_an_eval_client_tags_its_row_eval_and_leaves_the_day_alone(
    pg_server: str, seeded_schema: str
) -> None:
    # As the owner, the role the golden runner uses: the app role may not tag eval.
    conn = open_in_schema(pg_server, seeded_schema)
    job = Job(conn, answer("fire_three_units.json"))
    job.client = CappedClient(
        job.api, cap_usd=Decimal("2.00"), cap_tz="UTC", eval_run_id=job.run_id
    )
    doc = store_article(conn, job.store, "testville_fire.html")
    before = job.scalar("SELECT llm_spend_usd(now() - interval '1 day', now() + interval '1 day')")
    result = job.extract(doc)
    assert result.extraction_ok
    kind = job.scalar("SELECT run_kind FROM extraction WHERE raw_document_id = %s", doc)
    assert kind == "eval"
    after = job.scalar("SELECT llm_spend_usd(now() - interval '1 day', now() + interval '1 day')")
    assert after == before
    assert result.written == 3
    conn.close()


def _fire_again_with(edit: Any) -> dict[str, Any]:
    saved: dict[str, Any] = json.loads((RESPONSES / "fire_again.json").read_text(encoding="utf-8"))
    output = saved.pop("output")
    edit(output["events"][0])
    return response(json.dumps(output), **saved)


def test_a_paid_reply_holding_nul_is_still_recorded(conn: Conn) -> None:
    job = Job(conn, _fire_again_with(lambda e: e.update(cause="fire" + chr(0))))
    doc = store_article(conn, job.store, "testville_fire_again.html")
    result = job.extract(doc)
    assert result.extraction_ok
    paid = job.scalar("SELECT count(*) FROM extraction WHERE raw_document_id = %s", doc)
    assert paid == 1
    cause = job.scalar("SELECT cause FROM outage_event")
    assert cause == "fire"
    assert pending_documents(conn, PROMPT_VERSION, 50) == []
    conn.commit()


def test_a_failed_record_still_leaves_one_paid_row(
    conn: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Job(conn, answer("fire_again.json"))
    doc = store_article(conn, job.store, "testville_fire_again.html")

    def broken(*args: object, **kwargs: object) -> int:
        raise ValueError("insert refused")

    monkeypatch.setattr(pipeline, "_insert_extraction", broken)
    result = job.extract(doc)
    row = conn.execute(
        "SELECT status, cost_usd, tokens_in, raw_output, output, error FROM extraction"
        " WHERE raw_document_id = %s",
        (doc,),
    ).fetchone()
    conn.commit()
    assert row is not None
    assert row["status"] == "invalid_output"
    assert row["cost_usd"] > 0
    assert row["tokens_in"] == 1500
    assert (row["raw_output"], row["output"]) == (None, None)
    assert row["error"] == "record failed: ValueError"
    assert result.cost_usd == row["cost_usd"]
    assert job.reviews() == [("invalid_output", "record failed: ValueError")]
    assert pending_documents(conn, PROMPT_VERSION, 50) == []
    conn.commit()


def test_whitespace_evidence_goes_to_review_with_no_source(conn: Conn) -> None:
    job = Job(conn, _fire_again_with(lambda e: e.update(evidence="   ")))
    doc = store_article(conn, job.store, "testville_fire_again.html")
    job.extract(doc)
    assert "evidence_not_verbatim" in [r for r, _ in job.reviews()]
    assert job.scalar("SELECT count(*) FROM event_source WHERE btrim(evidence) = ''") == 0


def test_an_eval_client_on_another_run_is_refused(conn: Conn) -> None:
    job = Job(conn, answer("fire_again.json"))
    job.client = CappedClient(
        job.api, cap_usd=Decimal("2.00"), cap_tz="UTC", eval_run_id=job.run_id + 1
    )
    doc = store_article(conn, job.store, "testville_fire_again.html")
    with pytest.raises(ValueError, match="own job run"):
        job.extract(doc)
    assert job.api.calls == []


class OtherShapeClient:
    """A client stub whose outcome holds an object of another class."""

    eval_run_id = None
    run_kind = "production"

    def call(self, conn: Conn, request: Any, record: Any, *, fallback: Any = None) -> Any:
        from refinery_watch.llm.client import CallOutcome

        paid = CallOutcome("ok", "m", 1, 1, Decimal("0.000001"), False, None, "{}", None, None)
        record(paid)
        return replace(paid, output=cast(Any, object()))


def test_an_output_of_another_class_is_a_pipeline_error(conn: Conn) -> None:
    job = Job(conn)
    doc = store_article(conn, job.store, "testville_fire.html")
    result = extract_document(
        conn, cast(Any, OtherShapeClient()), job.store, job.matcher, job.refs, doc, job.run_id
    )
    assert not result.extraction_ok
    reasons = [r for r, _ in job.reviews()]
    assert reasons == ["pipeline_error"]
