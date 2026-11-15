"""The extraction job: pending documents to extraction rows, outage rows and review items."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from psycopg.types.json import Jsonb

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import Written, require_row
from refinery_watch.extract.matching import RefineryHit, RefineryMatcher, RefineryRef
from refinery_watch.extract.prompt import (
    PROMPT_VERSION,
    DocumentText,
    build_request,
    document_text,
)
from refinery_watch.extract.reference import load_source
from refinery_watch.extract.resolve import (
    Corroborated,
    KeptRefused,
    Resolution,
    Revised,
    order_for_write,
    review_candidate,
    write_candidate,
)
from refinery_watch.extract.review import add_review
from refinery_watch.extract.schema import ExtractionOutput
from refinery_watch.extract.validate import Candidate, Rejected, validate_event
from refinery_watch.llm.client import CallOutcome, CappedClient
from refinery_watch.objects import ObjectStoreError, RawReader
from refinery_watch.sources.text import content_sha256, decode_html, page_text

MAX_API_ATTEMPTS: Final = 3
ExtractionStatus = Literal["ok", "invalid_output", "api_error"]


@dataclass(slots=True)
class DocumentResult:
    """What one document produced, for the run summary."""

    called: bool = False
    cost_usd: Decimal = Decimal(0)
    extraction_ok: bool = False
    written: int = 0
    revised: int = 0
    corroborated: int = 0
    reviewed: int = 0

    def count(self, resolution: Resolution) -> None:
        if isinstance(resolution, Written):
            self.written += 1
        elif isinstance(resolution, Revised):
            self.revised += 1
        elif isinstance(resolution, Corroborated):
            self.corroborated += 1
        elif isinstance(resolution, KeptRefused):
            self.corroborated += 1
            self.reviewed += 1
        else:
            self.reviewed += 1


class HashMismatch(RuntimeError):  # noqa: N818
    """The text rebuilt from the stored object does not hash to the stored content_sha256."""


def pending_documents(conn: Conn, prompt_version: str, limit: int) -> list[int]:
    """Documents to send for this prompt version, oldest fetched first. Does not commit.

    A document is pending when it passed the pre-filter, is HTML, has no ok or invalid_output
    extraction and fewer than MAX_API_ATTEMPTS api_error rows for this version, and has no
    thin_page review item.
    """
    rows = conn.execute(
        "SELECT d.id FROM raw_document d"
        " WHERE d.prefilter_passed"
        " AND split_part(d.content_type, ';', 1) = 'text/html'"
        " AND NOT EXISTS (SELECT 1 FROM extraction e WHERE e.raw_document_id = d.id"
        "   AND e.prompt_version = %(v)s AND e.status IN ('ok', 'invalid_output'))"
        " AND (SELECT count(*) FROM extraction e WHERE e.raw_document_id = d.id"
        "   AND e.prompt_version = %(v)s AND e.status = 'api_error') < %(attempts)s"
        " AND NOT EXISTS (SELECT 1 FROM review_item r WHERE r.raw_document_id = d.id"
        "   AND r.reason = 'thin_page')"
        " ORDER BY d.fetched_at, d.id LIMIT %(limit)s",
        {"v": prompt_version, "attempts": MAX_API_ATTEMPTS, "limit": limit},
    ).fetchall()
    return [int(r["id"]) for r in rows]


def load_document_text(conn: Conn, store: RawReader, raw_document_id: int) -> DocumentText:
    """Rebuilds the text the hash and the pre-filter saw. No transaction is open during the read.

    The hash is checked over the page title, as the adapters take it, never the stored headline.
    """
    row = conn.execute(
        "SELECT source_id, object_key, content_sha256, headline, publication_date"
        " FROM raw_document WHERE id = %s",
        (raw_document_id,),
    ).fetchone()
    if row is None:
        conn.commit()
        raise LookupError(f"raw_document {raw_document_id} not found")
    source = load_source(conn, row["source_id"])
    conn.commit()
    data = store.get(row["object_key"])
    page = page_text(decode_html(data, None))
    if content_sha256(page.title, page.text) != row["content_sha256"]:
        raise HashMismatch(f"raw_document {raw_document_id} text does not match its hash")
    headline = row["headline"] or page.title or ""
    return document_text(raw_document_id, source, headline, page.text, row["publication_date"])


def _review(
    conn: Conn,
    result: DocumentResult,
    raw_document_id: int,
    extraction_id: int | None,
    candidate: Mapping[str, object],
    reason: str,
    detail: str,
) -> None:
    """Adds one review item on the open transaction. The caller commits."""
    add_review(conn, raw_document_id, extraction_id, candidate, reason, detail)
    result.reviewed += 1


def _extraction_status(outcome: CallOutcome) -> ExtractionStatus:
    if outcome.status in ("api_error", "timeout"):
        return "api_error"
    if outcome.status == "ok" and outcome.output is not None:
        return "ok"
    return "invalid_output"


def _insert_extraction(
    conn: Conn, raw_document_id: int, job_run_id: int, outcome: CallOutcome
) -> int:
    """The paid row. Inserted inside the client's call, in the transaction that holds the cap."""
    status = _extraction_status(outcome)
    output = outcome.output.model_dump(mode="json") if status == "ok" and outcome.output else None
    row = conn.execute(
        "INSERT INTO extraction (raw_document_id, job_run_id, model, prompt_version, tokens_in,"
        " tokens_out, cost_usd, status, raw_output, output, error)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            raw_document_id,
            job_run_id,
            outcome.model,
            PROMPT_VERSION,
            outcome.tokens_in,
            outcome.tokens_out,
            outcome.cost_usd,
            status,
            outcome.raw_output,
            Jsonb(output) if output is not None else None,
            None if status == "ok" else outcome.error or outcome.status,
        ),
    ).fetchone()
    return int(require_row(row)["id"])


def _failed_call_review(outcome: CallOutcome) -> tuple[str, str] | None:
    """The review for a call that returned but gave no usable object. None for API failures."""
    if outcome.status == "refused":
        return "model_refusal", outcome.error or f"refusal category={outcome.refusal_category}"
    if outcome.status == "truncated":
        return "output_truncated", outcome.error or "output truncated"
    if outcome.status == "ok" and outcome.output is None:
        return "invalid_output", outcome.error or "no valid output"
    return None


def _load(
    conn: Conn, store: RawReader, raw_document_id: int, result: DocumentResult
) -> DocumentText | None:
    try:
        return load_document_text(conn, store, raw_document_id)
    except (ObjectStoreError, HashMismatch) as exc:
        conn.rollback()
        _review(
            conn,
            result,
            raw_document_id,
            None,
            {"stage": "load"},
            "pipeline_error",
            f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        return None


def _notes(
    conn: Conn,
    result: DocumentResult,
    doc: DocumentText,
    extraction_id: int,
    output: ExtractionOutput,
    matcher: RefineryMatcher,
) -> None:
    """Review items for unmatched names, model doubts and a cut body, in one transaction."""
    rid = doc.raw_document_id
    for name in output.unmatched:
        found = matcher.find_name(name)
        if len(found) == 1:
            detail = f"{name}: suggested {found[0].refinery_id}"
            _review(
                conn,
                result,
                rid,
                extraction_id,
                {"name": name},
                "refinery_not_in_candidates",
                detail,
            )
        else:
            _review(conn, result, rid, extraction_id, {"name": name}, "unmatched_refinery", name)
    for line in output.needs_review:
        _review(conn, result, rid, extraction_id, {"note": line}, "model_needs_review", line)
    if doc.body_truncated:
        _review(conn, result, rid, extraction_id, {}, "body_truncated", "body cut at 30000 chars")
    conn.commit()


def _write(
    conn: Conn,
    result: DocumentResult,
    doc: DocumentText,
    extraction_id: int,
    output: ExtractionOutput,
    hits: Mapping[str, RefineryHit],
    refs: Mapping[str, RefineryRef],
    matcher: RefineryMatcher,
) -> None:
    """Step 5. No model call, fetch or object store read happens from here on."""
    checked = [validate_event(e, doc, hits, refs, extraction_id) for e in output.events]
    candidates = order_for_write([c for c in checked if isinstance(c, Candidate)])
    done = 0
    try:
        for rejected in (c for c in checked if isinstance(c, Rejected)):
            _review(
                conn,
                result,
                doc.raw_document_id,
                extraction_id,
                rejected.event.model_dump(mode="json"),
                rejected.reason,
                rejected.detail,
            )
        conn.commit()
        for cand in candidates:
            result.count(write_candidate(conn, cand))
            done += 1
        _notes(conn, result, doc, extraction_id, output, matcher)
    except Exception as exc:
        _pipeline_error(conn, result, doc, extraction_id, candidates[done:], exc)


def _pipeline_error(
    conn: Conn,
    result: DocumentResult,
    doc: DocumentText,
    extraction_id: int,
    unwritten: Sequence[Candidate],
    exc: Exception,
) -> None:
    conn.rollback()
    _review(
        conn,
        result,
        doc.raw_document_id,
        extraction_id,
        {"unwritten": [review_candidate(c) for c in unwritten]},
        "pipeline_error",
        f"{type(exc).__name__}: {exc}",
    )
    conn.commit()


def extract_document(
    conn: Conn,
    client: CappedClient,
    store: RawReader,
    matcher: RefineryMatcher,
    refs: Mapping[str, RefineryRef],
    raw_document_id: int,
    job_run_id: int,
) -> DocumentResult:
    """One document. The object store read and the model call come before any write.

    CapReached propagates with nothing sent and nothing recorded.
    """
    result = DocumentResult()
    doc = _load(conn, store, raw_document_id, result)
    if doc is None:
        return result
    found = [h for h in matcher.find(doc.headline + "\n" + doc.body) if h.refinery_id in refs]
    if not found:
        _review(conn, result, raw_document_id, None, {}, "no_candidates", "no refinery matched")
        conn.commit()
        return result
    hits = {h.refinery_id: h for h in found}
    paid: list[int] = []

    def record(outcome: CallOutcome) -> None:
        paid.append(_insert_extraction(conn, raw_document_id, job_run_id, outcome))

    request = build_request(doc, [refs[h.refinery_id] for h in found])
    try:
        outcome = client.call(conn, request, record)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    result.called = True
    result.cost_usd = outcome.cost_usd
    extraction_id = paid[0]
    failed = _failed_call_review(outcome)
    if failed is not None:
        _review(conn, result, raw_document_id, extraction_id, {}, failed[0], failed[1])
        conn.commit()
        return result
    if not isinstance(outcome.output, ExtractionOutput):
        return result
    result.extraction_ok = True
    _write(conn, result, doc, extraction_id, outcome.output, hits, refs, matcher)
    return result
