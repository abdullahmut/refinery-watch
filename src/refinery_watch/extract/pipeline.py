"""The extraction job: pending documents to extraction rows, outage rows and review items."""

import argparse
import logging
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Final, Literal

from psycopg import sql
from psycopg.types.json import Jsonb

from refinery_watch.config import (
    ConfigError,
    anthropic_api_key,
    app_database_url,
    object_store_settings,
    spend_cap_tz,
    spend_cap_usd,
)
from refinery_watch.db.connect import Conn, connect
from refinery_watch.db.events import NewEventRow, Written, require_row
from refinery_watch.extract.matching import RefineryHit, RefineryMatcher, RefineryRef
from refinery_watch.extract.prompt import (
    BODY_MAX_CHARS,
    PROMPT_VERSION,
    DocumentText,
    build_request,
    document_text,
)
from refinery_watch.extract.reference import load_refineries, load_source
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
from refinery_watch.extract.schema import ExtractedEvent, ExtractionOutput
from refinery_watch.extract.validate import Candidate, Rejected, validate_event
from refinery_watch.llm.client import (
    CallOutcome,
    CappedClient,
    CapReached,
    RunKind,
    anthropic_api,
    strip_nul,
)
from refinery_watch.llm.pricing import EXTRACT_TIMEOUT_S
from refinery_watch.objects import ObjectStoreError, RawReader, S3RawStore
from refinery_watch.sources.store import RunOutcome, finish_run, start_run
from refinery_watch.sources.text import content_sha256, decode_html, page_text

log = logging.getLogger(__name__)

JOB: Final = "extract"
DEFAULT_LIMIT: Final = 50
CAP_NOTE: Final = "cap_reached"
MAX_API_ATTEMPTS: Final = 3
API_FAILURES_TO_STOP: Final = 2
API_NOTE: Final = "api_errors"
RUN_BUDGET_S: Final = 25 * 60
BUDGET_NOTE: Final = "run_budget"
STALE_AFTER: Final = timedelta(minutes=90)
LOAD_FAILED: Final = "load_failed"
WRITE_FAILED: Final = "write_failed"
ExtractionStatus = Literal["ok", "invalid_output", "api_error"]


@dataclass(frozen=True, slots=True)
class EventOutcome:
    """One model event: as given, the row built from it, and what writing it returned.

    row is None when validate_event rejected it. resolution is None when rejected, or when a
    pipeline error left it unwritten.
    """

    event: ExtractedEvent
    row: NewEventRow | None
    resolution: Resolution | None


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
    api_failed: bool = False
    events: list[EventOutcome] = field(default_factory=list)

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
    extraction and fewer than MAX_API_ATTEMPTS api_error rows for this version, has no
    thin_page review item, and is not held by an open no_candidates or load-stage
    pipeline_error item. Resolving that item releases the document.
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
        " AND NOT EXISTS (SELECT 1 FROM review_item r WHERE r.raw_document_id = d.id"
        "   AND r.resolved_at IS NULL AND (r.reason = 'no_candidates'"
        "   OR (r.reason = 'pipeline_error' AND r.candidate->>'stage' = 'load')))"
        " ORDER BY d.fetched_at, d.id LIMIT %(limit)s",
        {"v": prompt_version, "attempts": MAX_API_ATTEMPTS, "limit": limit},
    ).fetchall()
    return [int(r["id"]) for r in rows]


def load_document_text(conn: Conn, store: RawReader, raw_document_id: int) -> DocumentText:
    """Rebuilds the text the hash and the pre-filter saw. No transaction is open during the read.

    The hash is checked over the page title, as the adapters take it, never the stored headline.
    """
    row = conn.execute(
        "SELECT source_id, object_key, content_sha256, headline, publication_date, charset"
        " FROM raw_document WHERE id = %s",
        (raw_document_id,),
    ).fetchone()
    if row is None:
        conn.commit()
        raise LookupError(f"raw_document {raw_document_id} not found")
    source = load_source(conn, row["source_id"])
    conn.commit()
    data = store.get(row["object_key"])
    page = page_text(decode_html(data, row["charset"]))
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


def _insert_row(conn: Conn, values: Mapping[str, object], run_kind: RunKind) -> int:
    """Inserts one extraction row. Production rows leave run_kind to its default: the app role
    may not insert that column."""
    columns = dict(values)
    if run_kind == "eval":
        columns["run_kind"] = run_kind
    statement = sql.SQL("INSERT INTO extraction ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(sql.Identifier(name) for name in columns),
        sql.SQL(", ").join(sql.Placeholder() for _ in columns),
    )
    row = conn.execute(statement, tuple(columns.values())).fetchone()
    return int(require_row(row)["id"])


def _insert_extraction(
    conn: Conn, raw_document_id: int, job_run_id: int, outcome: CallOutcome, run_kind: RunKind
) -> int:
    """The paid row. Inserted inside the client's call, in the transaction that holds the cap."""
    status = _extraction_status(outcome)
    output = outcome.output.model_dump(mode="json") if status == "ok" and outcome.output else None
    output = strip_nul(output)
    values: dict[str, object] = {
        "raw_document_id": raw_document_id,
        "job_run_id": job_run_id,
        "model": outcome.model,
        "prompt_version": PROMPT_VERSION,
        "tokens_in": outcome.tokens_in,
        "tokens_out": outcome.tokens_out,
        "cost_usd": outcome.cost_usd,
        "status": status,
        "raw_output": strip_nul(outcome.raw_output),
        "output": Jsonb(output) if output is not None else None,
        "error": None if status == "ok" else outcome.error or outcome.status,
    }
    return _insert_row(conn, values, run_kind)


def _insert_unrecorded(
    conn: Conn,
    raw_document_id: int,
    job_run_id: int,
    outcome: CallOutcome,
    run_kind: RunKind,
    exc: Exception,
) -> int:
    """A paid row for a call whose own row failed to insert: its tokens and cost, no output.

    invalid_output keeps the document from being sent and paid for again.
    """
    values: dict[str, object] = {
        "raw_document_id": raw_document_id,
        "job_run_id": job_run_id,
        "model": outcome.model,
        "prompt_version": PROMPT_VERSION,
        "tokens_in": outcome.tokens_in,
        "tokens_out": outcome.tokens_out,
        "cost_usd": outcome.cost_usd,
        "status": "invalid_output",
        "error": f"record failed: {type(exc).__name__}",
    }
    return _insert_row(conn, values, run_kind)


def _failed_call_review(outcome: CallOutcome) -> tuple[str, str] | None:
    """The review for a call that returned but gave no usable object. None for API failures."""
    if outcome.status == "refused":
        return "model_refusal", outcome.error or f"refusal category={outcome.refusal_category}"
    if outcome.status == "truncated":
        return "output_truncated", outcome.error or "output truncated"
    if outcome.status == "ok" and outcome.output is None:
        return "invalid_output", outcome.error or "no valid output"
    return None


def _failure_detail(code: str, exc: BaseException) -> str:
    """A fixed code, the class name and, for the object store, its error code. Exception text
    can carry request or article content, so it is not stored here and is logged at debug.
    """
    detail = f"{code}: {type(exc).__name__}"
    if isinstance(exc, ObjectStoreError):
        detail += f" {exc.code}"
    log.info("%s", detail)
    log.debug("%s: %s", detail, exc)
    return detail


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
            _failure_detail(LOAD_FAILED, exc),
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
        _review(
            conn,
            result,
            rid,
            extraction_id,
            {},
            "body_truncated",
            f"body cut at {BODY_MAX_CHARS} chars",
        )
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
    """The writes. No model call, fetch or object store read happens from here on."""
    checked = [validate_event(e, doc, hits, refs, extraction_id) for e in output.events]
    candidates = order_for_write([c for c in checked if isinstance(c, Candidate)])
    resolutions: dict[int, Resolution] = {}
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
            resolution = write_candidate(conn, cand)
            resolutions[id(cand)] = resolution
            result.count(resolution)
            done += 1
        _notes(conn, result, doc, extraction_id, output, matcher)
    except Exception as exc:
        _pipeline_error(conn, result, doc, extraction_id, candidates[done:], exc)
    result.events = [_event_outcome(c, resolutions) for c in checked]


def _event_outcome(
    checked: Candidate | Rejected, resolutions: Mapping[int, Resolution]
) -> EventOutcome:
    """In output order. Unwritten candidates keep their row with no resolution."""
    if isinstance(checked, Rejected):
        return EventOutcome(checked.event, None, None)
    return EventOutcome(checked.event, checked.row, resolutions.get(id(checked)))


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
        _failure_detail(WRITE_FAILED, exc),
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

    CapReached propagates with nothing sent and nothing recorded. An eval client must carry
    this job_run_id, or its per-run cap would sum the wrong rows.
    """
    if client.eval_run_id is not None and client.eval_run_id != job_run_id:
        raise ValueError("an eval client must record under its own job run")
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
    unrecorded: list[str] = []

    def record(outcome: CallOutcome) -> None:
        paid.append(_insert_extraction(conn, raw_document_id, job_run_id, outcome, client.run_kind))

    def fallback(outcome: CallOutcome, exc: Exception) -> None:
        paid.append(
            _insert_unrecorded(conn, raw_document_id, job_run_id, outcome, client.run_kind, exc)
        )
        unrecorded.append(f"record failed: {type(exc).__name__}")

    request = build_request(doc, [refs[h.refinery_id] for h in found])
    try:
        outcome = client.call(conn, request, record, fallback=fallback)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    result.called = True
    result.cost_usd = outcome.cost_usd
    extraction_id = paid[-1]
    failed = ("invalid_output", unrecorded[0]) if unrecorded else _failed_call_review(outcome)
    if failed is not None:
        _review(conn, result, raw_document_id, extraction_id, {}, failed[0], failed[1])
        conn.commit()
        return result
    if outcome.status in ("api_error", "timeout"):
        result.api_failed = True
        return result
    if not isinstance(outcome.output, ExtractionOutput):
        detail = f"output is {type(outcome.output).__name__}, not ExtractionOutput"
        _review(conn, result, raw_document_id, extraction_id, {}, "pipeline_error", detail)
        conn.commit()
        return result
    result.extraction_ok = True
    _write(conn, result, doc, extraction_id, outcome.output, hits, refs, matcher)
    return result


@dataclass(frozen=True, slots=True)
class RunSummary:
    documents: int
    calls: int
    written: int
    revised: int
    corroborated: int
    reviewed: int
    spent_usd: Decimal
    stopped_by_cap: bool
    halted: str | None = None


NOTHING: Final = RunSummary(0, 0, 0, 0, 0, 0, Decimal(0), stopped_by_cap=False)


def _summary(
    results: Sequence[DocumentResult], stopped_by_cap: bool, halted: str | None = None
) -> RunSummary:
    return RunSummary(
        documents=len(results),
        calls=sum(r.called for r in results),
        written=sum(r.written for r in results),
        revised=sum(r.revised for r in results),
        corroborated=sum(r.corroborated for r in results),
        reviewed=sum(r.reviewed for r in results),
        spent_usd=sum((r.cost_usd for r in results), Decimal(0)),
        stopped_by_cap=stopped_by_cap,
        halted=halted,
    )


def run(
    conn: Conn,
    client: CappedClient,
    store: RawReader,
    limit: int = DEFAULT_LIMIT,
    monotonic: Callable[[], float] = time.monotonic,
) -> RunSummary:
    """One extraction job run. A run already going makes this one a recorded skip.

    CapReached stops the loop; the rest wait for the next day. API_FAILURES_TO_STOP API
    failures in a row fail the run, so an outage does not use up every document's attempts.
    The run stops starting documents after RUN_BUDGET_S, well inside STALE_AFTER, so the next
    run never finds this one stale while it is still calling. Any other error fails the run
    and propagates.
    """
    run_id = start_run(conn, JOB, interval_min=0, stale_after=STALE_AFTER)
    if run_id is None:
        return NOTHING
    deadline = monotonic() + RUN_BUDGET_S
    results: list[DocumentResult] = []
    pending: list[int] = []
    stopped = False
    halted: str | None = None
    failures = 0
    try:
        refs = load_refineries(conn)
        matcher = RefineryMatcher(refs)
        by_id = {r.id: r for r in refs}
        pending = pending_documents(conn, PROMPT_VERSION, limit)
        conn.commit()
        for doc_id in pending:
            if monotonic() >= deadline:
                halted = BUDGET_NOTE
                break
            try:
                result = extract_document(conn, client, store, matcher, by_id, doc_id, run_id)
            except CapReached:
                stopped = True
                break
            results.append(result)
            failures = failures + 1 if result.api_failed else 0
            if failures >= API_FAILURES_TO_STOP:
                halted = API_NOTE
                break
    except Exception as exc:
        rows_out = sum(r.extraction_ok for r in results)
        finish_run(conn, run_id, RunOutcome("failed", len(pending), rows_out, _note(exc)))
        raise
    rows_out = sum(r.extraction_ok for r in results)
    if halted == API_NOTE:
        finish_run(conn, run_id, RunOutcome("failed", len(pending), rows_out, API_NOTE))
    elif halted == BUDGET_NOTE:
        finish_run(conn, run_id, RunOutcome("ok", len(pending), rows_out, BUDGET_NOTE))
    elif stopped:
        status: Literal["ok", "skipped"] = "ok" if results else "skipped"
        finish_run(conn, run_id, RunOutcome(status, len(pending), rows_out, CAP_NOTE))
    else:
        finish_run(conn, run_id, RunOutcome("ok", len(pending), rows_out, None))
    return _summary(results, stopped, halted)


def _note(exc: BaseException) -> str:
    """The class name only, for the same reason as _failure_detail. run() re-raises, so the
    traceback still reaches stderr."""
    log.debug("extract run failed: %s: %s", type(exc).__name__, exc)
    return type(exc).__name__


def main(argv: Sequence[str] | None = None) -> int:
    """python -m refinery_watch.extract run [--limit 50]"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    parser = argparse.ArgumentParser(prog="python -m refinery_watch.extract")
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.limit < 1:
        sys.stderr.write("--limit must be at least 1\n")
        return 2
    try:
        url = app_database_url()
        api_key = anthropic_api_key()
        cap = spend_cap_usd()
        cap_tz = spend_cap_tz()
        settings = object_store_settings()
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    client = CappedClient(anthropic_api(api_key, EXTRACT_TIMEOUT_S), cap_usd=cap, cap_tz=cap_tz)
    store = S3RawStore(settings)
    conn = connect(url)
    try:
        summary = run(conn, client, store, args.limit)
    finally:
        conn.close()
    log.info(
        "job=%s documents=%d calls=%d written=%d revised=%d corroborated=%d reviewed=%d"
        " spent_usd=%s stopped_by_cap=%s",
        JOB,
        summary.documents,
        summary.calls,
        summary.written,
        summary.revised,
        summary.corroborated,
        summary.reviewed,
        summary.spent_usd,
        summary.stopped_by_cap,
    )
    if summary.halted == API_NOTE:
        sys.stderr.write("extract stopped: the API failed twice in a row\n")
        return 1
    return 0
